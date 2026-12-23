"""工作台管理员认证、会话管理与请求校验。"""

import base64
import functools
import hashlib
import math
import os
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from flask import current_app, jsonify, request


@dataclass(frozen=True)
class AuthIdentity:
    """本次请求通过验证的身份，供路由判断权限和记录操作人。"""

    username: str  # 写入业务操作记录的账号标识
    source: str  # 凭据来源，决定是否需要校验 CSRF
    token: str = ""  # 会话注销所需的令牌，固定 API 身份留空
    csrf_hash: str = ""  # 该会话对应的 CSRF 令牌摘要


class AuthManager:
    """管理本地唯一的管理员账号、登录限制和持久化会话。"""

    COOKIE_NAME = "email_agent_session"  # 保存会话令牌的 Cookie 名
    CSRF_COOKIE_NAME = "email_agent_csrf"  # 前端读取 CSRF 令牌的 Cookie 名
    SESSION_HOURS = 12  # 会话从创建起的有效时长，单位为小时
    MAX_FAILED_LOGINS = 5  # 同一统计窗口内触发锁定的失败次数
    FAILURE_WINDOW_MINUTES = 15  # 从首次失败开始计数的窗口长度，单位为分钟
    LOCK_MINUTES = 15  # 触发限制后禁止登录的分钟数
    _USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")  # 允许的用户名字符及长度范围
    # 账号不存在时仍执行密码校验所用的占位摘要。
    _DUMMY_HASH = (
        "scrypt$16384$8$1$MDAwMDAwMDAwMDAwMDAwMA==$S-kZ5BqLNYLnw2lyoX8sKNGI2aw8kkPhCB6zyo7RqGc="
    )

    def __init__(self, db):
        """复用工作台数据库连接并初始化管理员、会话和登录限制表。"""
        self.db = db  # 管理员和邮件业务共用的数据库对象
        self.conn = db.conn  # 保存会话与登录记录的 SQLite 连接
        self._lock = threading.RLock()  # 串行化当前管理器中的认证写操作
        self._init_tables()

    @staticmethod
    def _now() -> datetime:
        """以带时区的 UTC 时间统一计算会话有效期和登录锁定窗口。"""
        return datetime.now(timezone.utc)

    @staticmethod
    def _encode(value: bytes) -> str:
        """将盐值或密码摘要转成适合保存为文本的 URL 安全 Base64。"""
        return base64.urlsafe_b64encode(value).decode("ascii")

    @staticmethod
    def _decode(value: str) -> bytes:
        """将存储的 Base64 文本还原为校验所需的字节。"""
        return base64.urlsafe_b64decode(value.encode("ascii"))

    @staticmethod
    def _token_hash(token: str) -> str:
        """生成令牌摘要，用于查找会话或核对 CSRF 令牌。"""
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _init_tables(self):
        """创建认证表和索引，数据库约束保证最多只有一名管理员。"""
        with self._lock:
            # 管理员表对常量 1 建唯一索引。即使两个进程同时初始化，数据库也只允许一条管理员记录。
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS auth_users (
                    username TEXT PRIMARY KEY COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_auth_single_administrator
                    ON auth_users((1));
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL COLLATE NOCASE,
                    csrf_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_username
                    ON auth_sessions(username);
                CREATE TABLE IF NOT EXISTS auth_login_attempts (
                    username TEXT NOT NULL COLLATE NOCASE,
                    client_key TEXT NOT NULL,
                    failed_count INTEGER NOT NULL,
                    window_started TEXT NOT NULL,
                    locked_until TEXT,
                    PRIMARY KEY (username, client_key)
                );
            """)
            self.conn.commit()

    def setup_required(self) -> bool:
        """仅在尚未创建管理员时允许首次设置。"""
        row = self.conn.execute("SELECT 1 FROM auth_users LIMIT 1").fetchone()
        return row is None

    @classmethod
    def validate_username(cls, username: str) -> str | None:
        """检查用户名格式，通过时返回 None，否则返回可展示的错误提示。"""
        if not cls._USERNAME_RE.fullmatch(username or ""):
            return "用户名需为 3-64 位字母、数字、点、横线或下划线"
        return None

    @staticmethod
    def validate_password(password: str) -> str | None:
        """检查密码长度和字符类别，返回首个未满足的条件。"""
        if len(password or "") < 12:
            return "密码长度不能少于 12 位"
        if len(password) > 256:
            return "密码长度不能超过 256 位"
        categories = sum(
            (
                any(char.islower() for char in password),
                any(char.isupper() for char in password),
                any(char.isdigit() for char in password),
                any(not char.isalnum() for char in password),
            )
        )
        if categories < 3:
            return "密码需包含大小写字母、数字和符号中的至少三类"
        return None

    @classmethod
    def hash_password(cls, password: str) -> str:
        """生成包含算法、参数、随机盐和密码摘要的存储字符串。"""
        # 每个密码使用独立的随机盐。将参数一起保存，校验旧记录时可复用当时的计算方式。
        salt = secrets.token_bytes(16)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
        return f"scrypt$16384$8$1${cls._encode(salt)}${cls._encode(digest)}"

    @classmethod
    def _verify_hash(cls, password: str, encoded: str) -> bool:
        """按记录中的参数核对密码，遇到不支持的算法或无效格式时拒绝登录。"""
        try:
            algorithm, n, r, p, salt, expected = encoded.split("$", 5)
            if algorithm != "scrypt":
                return False
            expected_bytes = cls._decode(expected)
            actual = hashlib.scrypt(
                password.encode("utf-8"),
                salt=cls._decode(salt),
                n=int(n),
                r=int(r),
                p=int(p),
                dklen=len(expected_bytes),
            )
            return secrets.compare_digest(actual, expected_bytes)
        except (ValueError, TypeError):
            return False

    def setup_admin(self, username: str, password: str) -> tuple[bool, str]:
        """校验并首次创建管理员，返回创建结果及失败原因。"""
        username_error = self.validate_username(username)
        if username_error:
            return False, username_error
        password_error = self.validate_password(password)
        if password_error:
            return False, password_error
        now = self._now().isoformat()
        with self._lock:
            if not self.setup_required():
                return False, "管理员已经初始化"
            try:
                self.conn.execute(
                    "INSERT INTO auth_users(username, password_hash, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (username, self.hash_password(password), now, now),
                )
                self.conn.commit()
            except sqlite3.IntegrityError:
                self.conn.rollback()
                return False, "管理员已经初始化"
        return True, ""

    def verify_password(self, username: str, password: str) -> bool:
        """核对本地管理员凭据，账号不存在时也执行密码验证计算。"""
        row = self.conn.execute(
            "SELECT password_hash FROM auth_users WHERE username=?", (username,)
        ).fetchone()
        # 用户名不存在时也执行一次相同的密码计算，减小两种失败路径的耗时差异。
        encoded = row["password_hash"] if row else self._DUMMY_HASH
        verified = self._verify_hash(password, encoded)
        return bool(row) and verified

    def create_session(self, username: str) -> tuple[str, str]:
        """保存新会话并依次返回会话令牌与配对的 CSRF 令牌。"""
        # 会话令牌和 CSRF 令牌分别生成。数据库只保存两者的哈希值，原值返回给客户端。
        token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        now = self._now()
        expires_at = now + timedelta(hours=self.SESSION_HOURS)
        with self._lock:
            self._delete_expired_sessions(now)
            self.conn.execute(
                "INSERT INTO auth_sessions(token_hash, username, csrf_hash, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    self._token_hash(token),
                    username,
                    self._token_hash(csrf_token),
                    now.isoformat(),
                    expires_at.isoformat(),
                ),
            )
            self.conn.commit()
        return token, csrf_token

    def authenticate(self, token: str, source: str = "bearer") -> AuthIdentity | None:
        """验证请求凭据并撤销过期会话，认证失败返回 None。"""
        if not token:
            return None
        api_token = os.getenv("EMAIL_AGENT_API_TOKEN", "")
        # 固定 API 令牌只接受显式的 Bearer 请求，浏览器 Cookie 仍需匹配有效的会话记录。
        if source == "bearer" and api_token and secrets.compare_digest(token, api_token):
            return AuthIdentity("mcpilot", "api_token")
        row = self.conn.execute(
            "SELECT username, csrf_hash, expires_at FROM auth_sessions WHERE token_hash=?",
            (self._token_hash(token),),
        ).fetchone()
        if not row:
            return None
        try:
            expires_at = datetime.fromisoformat(row["expires_at"])
        except (TypeError, ValueError):
            # 无法解析有效期时按过期处理，统一走下方的撤销流程。
            expires_at = self._now() - timedelta(seconds=1)
        if expires_at <= self._now():
            self.revoke_session(token)
            return None
        return AuthIdentity(row["username"], source, token, row["csrf_hash"])

    def verify_csrf(self, identity: AuthIdentity, csrf_token: str) -> bool:
        """对使用 Cookie 认证的请求核对会话绑定的 CSRF 令牌。"""
        # 浏览器会自动携带会话 Cookie，使用它认证的写请求还需提交配对的 CSRF 令牌。
        return bool(
            identity.source != "cookie"
            or csrf_token
            and secrets.compare_digest(identity.csrf_hash, self._token_hash(csrf_token))
        )

    def revoke_session(self, token: str):
        """按令牌摘要注销指定会话，保留同一用户的其他会话。"""
        if not token:
            return
        with self._lock:
            self.conn.execute(
                "DELETE FROM auth_sessions WHERE token_hash=?", (self._token_hash(token),)
            )
            self.conn.commit()

    def revoke_user_sessions(self, username: str):
        """注销该账号在所有设备上保存的会话。"""
        with self._lock:
            self.conn.execute("DELETE FROM auth_sessions WHERE username=?", (username,))
            self.conn.commit()

    def _delete_expired_sessions(self, now: datetime | None = None):
        """清理截至指定时刻已过期的会话，由调用方提交事务。"""
        now = now or self._now()
        self.conn.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (now.isoformat(),))

    def lock_seconds(self, username: str, client_key: str) -> int:
        """计算该用户名和客户端组合剩余的锁定秒数，未锁定时返回零。"""
        row = self.conn.execute(
            "SELECT locked_until FROM auth_login_attempts WHERE username=? AND client_key=?",
            (username, client_key),
        ).fetchone()
        if not row or not row["locked_until"]:
            return 0
        try:
            remaining = (datetime.fromisoformat(row["locked_until"]) - self._now()).total_seconds()
        except (TypeError, ValueError):
            return 0
        return max(0, math.ceil(remaining))

    def record_login_failure(self, username: str, client_key: str) -> int:
        """记录本次失败，达到阈值时锁定登录并返回剩余等待秒数。"""
        now = self._now()
        with self._lock:
            row = self.conn.execute(
                "SELECT failed_count, window_started, locked_until FROM auth_login_attempts "
                "WHERE username=? AND client_key=?",
                (username, client_key),
            ).fetchone()
            if row and row["locked_until"]:
                remaining = self.lock_seconds(username, client_key)
                if remaining:
                    return remaining
            # 按用户名和来源分别计数。窗口从首次失败开始，后续失败不会延长统计窗口。
            fresh_window = True
            if row:
                try:
                    started = datetime.fromisoformat(row["window_started"])
                    fresh_window = now - started >= timedelta(minutes=self.FAILURE_WINDOW_MINUTES)
                except (TypeError, ValueError):
                    pass
            failed_count = 1 if not row or fresh_window else int(row["failed_count"]) + 1
            window_started = (
                now if not row or fresh_window else datetime.fromisoformat(row["window_started"])
            )
            locked_until = None
            if failed_count >= self.MAX_FAILED_LOGINS:
                locked_until = now + timedelta(minutes=self.LOCK_MINUTES)
            self.conn.execute(
                """
                INSERT INTO auth_login_attempts
                    (username, client_key, failed_count, window_started, locked_until)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(username, client_key) DO UPDATE SET
                    failed_count=excluded.failed_count,
                    window_started=excluded.window_started,
                    locked_until=excluded.locked_until
            """,
                (
                    username,
                    client_key,
                    failed_count,
                    window_started.isoformat(),
                    locked_until.isoformat() if locked_until else None,
                ),
            )
            self.conn.commit()
        return self.LOCK_MINUTES * 60 if locked_until else 0

    def clear_login_failures(self, username: str, client_key: str):
        """登录成功后清除对应用户名和客户端的失败记录。"""
        with self._lock:
            self.conn.execute(
                "DELETE FROM auth_login_attempts WHERE username=? AND client_key=?",
                (username, client_key),
            )
            self.conn.commit()

    def change_password(
        self, username: str, current_password: str, new_password: str
    ) -> tuple[bool, str]:
        """校验原密码和新密码，更新成功后要求所有设备重新登录。"""
        if not self.verify_password(username, current_password):
            return False, "当前密码错误"
        password_error = self.validate_password(new_password)
        if password_error:
            return False, password_error
        now = self._now().isoformat()
        # 改密和清除该账号的全部会话一起提交，其他设备也要重新登录。
        with self._lock:
            self.conn.execute(
                "UPDATE auth_users SET password_hash=?, updated_at=? WHERE username=?",
                (self.hash_password(new_password), now, username),
            )
            self.conn.execute("DELETE FROM auth_sessions WHERE username=?", (username,))
            self.conn.commit()
        return True, ""


def get_auth_manager() -> AuthManager:
    """获取当前 Flask 应用绑定的认证管理器。"""
    return current_app.extensions["auth"]


def current_identity() -> AuthIdentity | None:
    """从请求提取并验证凭据，显式 Bearer 令牌优先于会话 Cookie。"""
    auth_header = request.headers.get("Authorization", "")
    # 显式提供 Bearer 凭据时优先验证它，验证失败也不沿用浏览器中已有的会话。
    if auth_header.startswith("Bearer "):
        return get_auth_manager().authenticate(auth_header[7:], "bearer")
    token = request.cookies.get(AuthManager.COOKIE_NAME, "")
    return get_auth_manager().authenticate(token, "cookie")


def token_required(function):
    """要求受保护的接口通过会话或 API 令牌认证。"""

    @functools.wraps(function)
    def decorated(*args, **kwargs):
        """拦截未认证请求，写操作还需通过相应的 CSRF 检查。"""
        identity = current_identity()
        if not identity:
            return jsonify({"error": "认证令牌无效或已过期"}), 401
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            csrf_token = request.headers.get("X-CSRF-Token", "")
            if not get_auth_manager().verify_csrf(identity, csrf_token):
                return jsonify({"error": "安全校验失败，请刷新页面后重试"}), 403
        # 把已校验的身份放在当前请求上，业务接口据此记录审批人和操作人。
        request.current_user = identity.username
        request.current_auth = identity
        return function(*args, **kwargs)

    return decorated


def get_current_user() -> str | None:
    """读取已验证的操作人账号，尚未认证时返回 None。"""
    return getattr(request, "current_user", None)


def set_auth_cookies(response, token: str, csrf_token: str):
    """将会话及 CSRF 令牌分别写入响应 Cookie，并与会话有效期保持一致。"""
    secure = request.is_secure or os.getenv("EMAIL_AGENT_SECURE_COOKIES", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    # 会话 Cookie 对脚本不可见。前端读取配对的 CSRF Cookie，将令牌写入请求头。
    max_age = AuthManager.SESSION_HOURS * 60 * 60
    response.set_cookie(
        AuthManager.COOKIE_NAME,
        token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="Strict",
        path="/",
    )
    response.set_cookie(
        AuthManager.CSRF_COOKIE_NAME,
        csrf_token,
        max_age=max_age,
        httponly=False,
        secure=secure,
        samesite="Strict",
        path="/",
    )
    return response


def clear_auth_cookies(response):
    """通知浏览器清除会话和 CSRF 两个 Cookie。"""
    response.delete_cookie(AuthManager.COOKIE_NAME, path="/", samesite="Strict")
    response.delete_cookie(AuthManager.CSRF_COOKIE_NAME, path="/", samesite="Strict")
    return response
