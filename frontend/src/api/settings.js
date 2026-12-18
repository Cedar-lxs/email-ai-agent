import request from '@/utils/request'

export const settingsApi = {
  get() {
    return request.get('/settings')
  },

  setMode(mode) {
    return request.put('/settings/mode', { mode })
  },

  // 邮箱测试只验证 IMAP 登录，无法据此判断 SMTP 投递是否成功。
  testMail() {
    return request.post('/settings/test-mail', null, { timeout: 70000 })
  },

  testAi() {
    return request.post('/settings/test-ai', null, { timeout: 70000 })
  }
}
