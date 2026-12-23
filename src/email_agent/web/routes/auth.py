"""管理员初始化、登录、会话校验和密码管理。"""

from flask import jsonify, make_response, request

from email_agent.web.auth import (
    clear_auth_cookies,
    current_identity,
    get_auth_manager,
    get_current_user,
    set_auth_cookies,
    token_required,
)

from .blueprint import bp


def _string_fields(*names):
    """按参数顺序提取 JSON 字符串，结构或字段类型不符时返回 None。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    # 缺失字段按空字符串交给业务校验，显式传入的数字、数组或 null 则直接视为格式错误。
    values = tuple(data.get(name, "") for name in names)
    return values if all(isinstance(value, str) for value in values) else None


def _login_throttled(retry_after: int):
    """返回 HTTP 429 并通过 Retry-After 告知最短等待秒数。"""
    response = jsonify({"error": "登录尝试过多，请稍后再试"})
    response.status_code = 429
    # 用剩余秒数通知客户端何时可以再次尝试，和服务端的锁定时限保持一致。
    response.headers["Retry-After"] = str(retry_after)
    return response


@bp.get("/auth/status")
def auth_status():
    """返回管理员初始化状态与当前请求的登录状态。"""
    manager = get_auth_manager()
    identity = current_identity()
    # 浏览器会话需要配套的 CSRF Cookie，缺失或不匹配时撤销旧会话。
    if identity and identity.source == "cookie":
        csrf_token = request.cookies.get(manager.CSRF_COOKIE_NAME, "")
        if not manager.verify_csrf(identity, csrf_token):
            manager.revoke_session(identity.token)
            identity = None
    payload = {
        "setup_required": manager.setup_required(),
        "authenticated": bool(identity),
    }
    if identity:
        payload["username"] = identity.username
    return jsonify(payload)


@bp.post("/auth/setup")
def setup_admin():
    """首次设置管理员并创建浏览器会话，已完成设置时拒绝重复创建。"""
    manager = get_auth_manager()
    if not manager.setup_required():
        return jsonify({"error": "管理员已经初始化", "setup_required": False}), 409
    fields = _string_fields("username", "password", "confirm_password")
    if fields is None:
        return jsonify({"error": "用户名和密码格式无效"}), 400
    username, password, confirm_password = fields
    username = username.strip()
    if password != confirm_password:
        return jsonify({"error": "两次输入的密码不一致"}), 400
    created, error = manager.setup_admin(username, password)
    if not created:
        status = 409 if not manager.setup_required() else 400
        return jsonify({"error": error, "setup_required": manager.setup_required()}), status
    token, csrf_token = manager.create_session(username)
    response = make_response(
        jsonify(
            {
                "username": username,
                "csrf_token": csrf_token,
                "message": "管理员创建成功",
            }
        ),
        201,
    )
    return set_auth_cookies(response, token, csrf_token)


@bp.post("/auth/login")
def login():
    """登录前检查锁定时间，密码错误时累积当前来源的失败次数。"""
    fields = _string_fields("username", "password")
    if fields is None:
        return jsonify({"error": "用户名和密码格式无效"}), 400
    username, password = fields
    username = username.strip()

    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400
    if len(username) > 64 or len(password) > 256:
        return jsonify({"error": "用户名或密码长度无效"}), 400

    manager = get_auth_manager()
    if manager.setup_required():
        return jsonify({"error": "请先创建管理员", "setup_required": True}), 409
    client_key = request.remote_addr or "unknown"
    retry_after = manager.lock_seconds(username, client_key)
    if retry_after:
        return _login_throttled(retry_after)
    if not manager.verify_password(username, password):
        retry_after = manager.record_login_failure(username, client_key)
        if retry_after:
            return _login_throttled(retry_after)
        return jsonify({"error": "用户名或密码错误"}), 401

    manager.clear_login_failures(username, client_key)
    token, csrf_token = manager.create_session(username)
    response = make_response(
        jsonify({"username": username, "csrf_token": csrf_token, "message": "登录成功"})
    )
    return set_auth_cookies(response, token, csrf_token)


@bp.get("/auth/verify")
@token_required
def verify_token():
    """返回通过会话或 API 令牌验证的用户名。"""
    return jsonify({"username": get_current_user(), "message": "认证有效"})


@bp.post("/auth/logout")
@token_required
def logout():
    """撤销当前会话并清除浏览器中的认证信息。"""
    identity = request.current_auth
    if identity.token:
        get_auth_manager().revoke_session(identity.token)
    return clear_auth_cookies(jsonify({"message": "已登出"}))


@bp.post("/auth/password")
@token_required
def change_password():
    """校验新旧密码并清除登录信息，禁止用固定 API 令牌改密。"""
    identity = request.current_auth
    # 集成程序的固定令牌与本地管理员账号分开管理，不能用它修改管理员密码。
    if identity.source == "api_token":
        return jsonify({"error": "API 令牌不能修改管理员密码"}), 403
    fields = _string_fields("current_password", "new_password", "confirm_password")
    if fields is None:
        return jsonify({"error": "密码格式无效"}), 400
    current_password, new_password, confirm_password = fields
    if any(len(value) > 256 for value in fields):
        return jsonify({"error": "密码长度不能超过 256 位"}), 400
    if new_password != confirm_password:
        return jsonify({"error": "两次输入的新密码不一致"}), 400
    changed, error = get_auth_manager().change_password(
        identity.username, current_password, new_password
    )
    if not changed:
        status = 401 if error == "当前密码错误" else 400
        return jsonify({"error": error}), status
    return clear_auth_cookies(jsonify({"message": "密码已修改，请重新登录"}))
