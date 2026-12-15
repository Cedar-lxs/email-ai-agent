import request from '@/utils/request'

// 同一收件任务可能有多次投递。重试分析用任务 ID，确认或重发用具体的投递 ID。
const jobPath = (jobId) => encodeURIComponent(String(jobId || ''))
const deliveryPath = (deliveryId) => encodeURIComponent(String(deliveryId || ''))

export const operationsApi = {
  list(params) {
    return request.get('/operations/mail-jobs', { params })
  },
  detail(jobId) {
    return request.get(`/operations/mail-jobs/${jobPath(jobId)}`)
  },
  retry(jobId, reason) {
    return request.post(`/operations/mail-jobs/${jobPath(jobId)}/retry`, { reason })
  },
  escalate(jobId, reason) {
    return request.post(`/operations/mail-jobs/${jobPath(jobId)}/escalate`, { reason })
  },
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
