import request from '@/utils/request'

// 将任务编号作为单个路径片段传递，重试分析和转人工都以任务为单位。
const jobPath = (jobId) => encodeURIComponent(String(jobId || ''))
// 投递编号仅定位一次发送尝试，确认结果时必须使用对应的编号。
const deliveryPath = (deliveryId) => encodeURIComponent(String(deliveryId || ''))

export const operationsApi = {
  // 分页查询需要排查的收件任务。
  list(params) {
    return request.get('/operations/mail-jobs', { params })
  },
  // 按任务编号读取处理事件和各次投递记录。
  detail(jobId) {
    return request.get(`/operations/mail-jobs/${jobPath(jobId)}`)
  },
  // 登记重试原因，让后台重新处理这项收件任务。
  retry(jobId, reason) {
    return request.post(`/operations/mail-jobs/${jobPath(jobId)}/retry`, { reason })
  },
  // 记录转人工原因，交由人工跟进该任务。
  escalate(jobId, reason) {
    return request.post(`/operations/mail-jobs/${jobPath(jobId)}/escalate`, { reason })
  },
  // 人工核实原投递已成功后补记结果，不会再次发信。
  confirmSent(deliveryId, reason) {
    return request.post(`/operations/deliveries/${deliveryPath(deliveryId)}/confirm-sent`, {
      reason
    })
  },
  // 授权重发会发起新的投递。若结果仍未知，需核实发送记录后再处理。
  authorizeResend(deliveryId, reason) {
    return request.post(`/operations/deliveries/${deliveryPath(deliveryId)}/authorize-resend`, {
      reason
    })
  }
}
