import request from '@/utils/request'

// 邮件 ID 可能包含斜线、尖括号等字符，作为单个路径参数编码。
const messagePath = (messageId) => encodeURIComponent(String(messageId || ''))

export const mailApi = {
  // 获取邮件列表
  getList(params) {
    return request.get('/mails', { params })
  },

  // 获取邮件详情
  getDetail(messageId) {
    return request.get(`/mails/${messagePath(messageId)}`)
  },

  // 图片预览和附件下载由浏览器直接访问文件地址，绕开只接收 JSON 的响应拦截器。
  mediaUrl(messageId, mediaId) {
    return `/api/mails/${messagePath(messageId)}/media/${encodeURIComponent(String(mediaId || ''))}`
  },

  attachmentUrl(messageId, attachmentId) {
    return `/api/mails/${messagePath(messageId)}/attachments/${encodeURIComponent(String(attachmentId || ''))}`
  },

  // 保存草稿
  saveDraft(messageId, body) {
    return request.post(`/mails/${messagePath(messageId)}/save`, { body })
  },

  // 批准并发送
  approve(messageId, body) {
    return request.post(`/mails/${messagePath(messageId)}/approve`, { body })
  },

  // 拒绝草稿
  reject(messageId, reason) {
    return request.post(`/mails/${messagePath(messageId)}/reject`, { reason })
  },

  // 删除邮件
  delete(messageIds) {
    return request.post('/mails/delete', { message_ids: messageIds })
  },

  // 获取统计信息
  getStats() {
    return request.get('/mails/stats')
  }
}
