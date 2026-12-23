import request from '@/utils/request'

export const settingsApi = {
  // 读取工作台允许展示的配置，响应中不含密码和 API 密钥。
  get() {
    return request.get('/settings')
  },

  // 立即更新运行时的发送模式，并将选择保存到数据库。
  setMode(mode) {
    return request.put('/settings/mode', { mode })
  },

  // 邮箱测试只验证 IMAP 登录，无法据此判断 SMTP 投递是否成功。
  testMail() {
    return request.post('/settings/test-mail', null, { timeout: 70000 })
  },

  // 向当前对话模型发送固定的短请求，检查服务能否正常响应。
  testAi() {
    return request.post('/settings/test-ai', null, { timeout: 70000 })
  },

  // 用固定文本检测向量服务，并取得当前模型的知识分片覆盖情况。
  testEmbedding() {
    return request.post('/settings/test-embedding', null, { timeout: 30000 })
  }
}
