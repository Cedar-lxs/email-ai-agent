import request from '@/utils/request'

// 邮件编号可能以斜线开头。使用查询参数，防止浏览器或服务器规范化路径时修改编号。
const byId = (id) => ({ params: { message_id: id } })

export const ticketsApi = {
  // 按状态、关键词和负责人分页加载人工工单。
  list(params) {
    return request.get('/tickets', { params })
  },
  // 用来源邮件标识获取工单当前版本与跟进历史。
  detail(id) {
    return request.get('/tickets/detail', byId(id))
  },
  // 提交工单动作和读取时的版本号，只更新跟进记录，不发送邮件。
  update(id, action) {
    return request.post('/tickets/actions', action, byId(id))
  }
}
