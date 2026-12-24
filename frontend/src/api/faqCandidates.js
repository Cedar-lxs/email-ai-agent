import request from '@/utils/request'

// 候选独立于知识文件，只有人工确认入库时才会触发索引重建。
const base = '/faq-candidates'

export const faqApi = {
  // 只读查询当前邮件是否可提名，允许路由切换时取消请求。
  availability(messageId, signal) {
    return request.get(base + '/availability', { params: { message_id: messageId }, signal })
  },

  // 仅提交邮件编号，原文和实际投递状态由服务端核对。
  capture(messageId) {
    return request.post(base + '/capture', { message_id: messageId })
  },

  // 加载某种审核状态下的指定页。
  list(status, page) {
    return request.get(base, { params: { status, page } })
  },

  // 保存、拒绝或人工确认入库；发布预留索引重建时间。
  review(id, action, payload) {
    return request.post(base + '/' + id + '/' + action, payload, {
      timeout: action === 'publish' ? 120000 : 30000
    })
  }
}
