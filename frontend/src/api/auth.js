import request from '@/utils/request'

export const authApi = {
  // 登录页可在未登录时查询此接口，借此判断是否需要首次创建管理员。
  status() {
    return request.get('/auth/status')
  },

  setup(username, password, confirmPassword) {
    return request.post('/auth/setup', {
      username,
      password,
      confirm_password: confirmPassword
    })
  },

  // 登录
  login(username, password) {
    return request.post('/auth/login', { username, password })
  },

  // 校验当前浏览器会话
  verify() {
    return request.get('/auth/verify')
  },

  // 登出
  logout() {
    return request.post('/auth/logout')
  },

  changePassword(currentPassword, newPassword, confirmPassword) {
    return request.post('/auth/password', {
      current_password: currentPassword,
      new_password: newPassword,
      confirm_password: confirmPassword
    })
  }
}
