import request from '@/utils/request'

// 邮件 ID 可能包含斜线、尖括号等字符，作为单个路径参数编码。
const messagePath = (messageId) => encodeURIComponent(String(messageId || ''))

export const mailApi = {
  // 按状态和关键词分页查询邮件，返回当前页及匹配总数。
  getList(params) {
    return request.get('/mails', { params })
  },

  // 读取来信、草稿版本和 AI 处理依据，供审核页核对。
  getDetail(messageId) {
    return request.get(`/mails/${messagePath(messageId)}`)
  },

  // 重新识别技术问题并检索本地依据。version 防止覆盖其他客服刚刚处理的工单。
  async redraft(messageId, version, intent, signal) {
    let result = await request.post(
      `/mails/${messagePath(messageId)}/redraft`,
      { version, intent }, // intent 为空时采用本轮 AI 分类，否则使用客服选择的技术分类。
      { headers: { Prefer: 'respond-async' }, signal } // 后台生成，不长时间占用工作台请求。
    )
    // 页面离开时停止轮询，后台任务仍会独立完成。查询进度不重复提交原始请求。
    while (result.status === 'running' && !signal.aborted) {
      await new Promise((resolve) => setTimeout(resolve, 1500))
      if (signal.aborted) break
      result = await request.get(`/redrafts/${encodeURIComponent(result.task)}`, { signal })
    }
    return result
  },

  // 生成邮件原件的下载地址，由浏览器直接请求文件。
  originalUrl(messageId) {
    return `/api/mails/${messagePath(messageId)}/original`
  },

  // 图片预览和附件下载由浏览器直接访问文件地址，绕开只接收 JSON 的响应拦截器。
  mediaUrl(messageId, mediaId) {
    return `/api/mails/${messagePath(messageId)}/media/${encodeURIComponent(String(mediaId || ''))}`
  },

  // 用邮件标识和附件标识共同定位下载文件，避免同名附件混淆。
  attachmentUrl(messageId, attachmentId) {
    return `/api/mails/${messagePath(messageId)}/attachments/${encodeURIComponent(String(attachmentId || ''))}`
  },

  // 仅保存编辑后的正文。draft_version 是打开草稿时读取的版本，用于检查并发修改。
  saveDraft(messageId, body, version) {
    return request.post(`/mails/${messagePath(messageId)}/save`, { body, draft_version: version })
  },

  // 批准当前版本并请求投递，省略正文时使用服务端保存的草稿。
  approve(messageId, body, version) {
    return request.post(`/mails/${messagePath(messageId)}/approve`, {
      body,
      draft_version: version
    })
  },

  // 提交拒绝原因和草稿版本，供后续核对审核记录。
  reject(messageId, reason, version) {
    return request.post(`/mails/${messagePath(messageId)}/reject`, {
      reason,
      draft_version: version
    })
  },

  // 按邮件标识提交删除请求，以响应中的实际删除清单为准。
  delete(messageIds, version) {
    return request.post('/mails/delete', { message_ids: messageIds, draft_version: version })
  },

  // 读取邮件状态分布、当前发送模式、异常任务和运行告警数量。
  getStats() {
    return request.get('/mails/stats')
  }
}
