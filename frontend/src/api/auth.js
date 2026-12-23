import request from '@/utils/request'

export const authApi = {
  // 登录页可在未登录时查询此接口，借此判断是否需要首次创建管理员。
  status() {
    return request.get('/auth/status')
  },

  // 首次创建管理员并建立浏览器会话，确认密码由服务端再次核对。
  setup(username, password, confirmPassword) {
    return request.post('/auth/setup', {
      username,
      password,
      confirm_password: confirmPassword
    })
  },

  // 提交用户名和密码，由后端签发会话 Cookie。
  login(username, password) {
    return request.post('/auth/login', { username, password })
  },

  // 校验浏览器当前会话，返回已认证的用户名。
  verify() {
    return request.get('/auth/verify')
  },

  // 撤销当前会话并清除浏览器认证信息。
  logout() {
    return request.post('/auth/logout')
  },

  // 用当前密码验证身份，同时提交新密码及其确认值。
  changePassword(currentPassword, newPassword, confirmPassword) {
    return request.post('/auth/password', {
      current_password: currentPassword,
      new_password: newPassword,
      confirm_password: confirmPassword
    })
  }
}
