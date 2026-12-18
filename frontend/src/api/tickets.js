import request from '@/utils/request'

// 邮件编号可能以斜线开头。使用查询参数，防止浏览器或服务器规范化路径时修改编号。
const byId = (id) => ({ params: { message_id: id } })

export const ticketsApi = {
  list(params) {
    return request.get('/tickets', { params })
  },
  detail(id) {
    return request.get('/tickets/detail', byId(id))
  },
  update(id, action) {
    return request.post('/tickets/actions', action, byId(id))
  }
}
