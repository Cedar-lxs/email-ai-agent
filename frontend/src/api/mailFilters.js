import request from '@/utils/request'

// 过滤箱复用工作台会话与 CSRF 请求封装。所有恢复请求只提交列表返回的来源和编号。
export const mailFiltersApi = {
  // 按发件人或主题查询过滤摘要，连同当前生效的收件规则一起返回。
  list(params) {
    return request.get('/mail-filters', { params })
  },
  // 创建精确发件邮箱规则或关键词规则，不追溯历史记录。
  addRule(kind, value) {
    return request.post('/mail-filters/rules', { kind, value })
  },
  // 通过服务器分配的不可复用编号停用规则。
  removeRule(id) {
    return request.post('/mail-filters/rules/remove', { id })
  },
  // 仅在用户选择预览时获取纯文本，单次限一封。
  preview({ source, id }) {
    return request.post('/mail-filters/preview', { source, id })
  },
  // 保留原处理状态恢复历史邮件，或将新收到的本地原件恢复为人工工单。
  restore({ source, id }) {
    return request.post('/mail-filters/restore', { source, id })
  }
}
