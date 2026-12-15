import request from '@/utils/request'

const alertPath = (alertId) => encodeURIComponent(String(alertId || ''))

export const monitoringApi = {
  summary() {
    return request.get('/monitoring/summary')
  },
  alerts(params) {
    return request.get('/monitoring/alerts', { params })
  },
  detail(alertId) {
    return request.get(`/monitoring/alerts/${alertPath(alertId)}`)
  },
  acknowledge(alertId, reason) {
    return request.post(`/monitoring/alerts/${alertPath(alertId)}/acknowledge`, { reason })
  },
  // 立即检查会触发一次后台规则评估。仅刷新页面时调用 summary 和 alerts 即可。
  run() {
    return request.post('/monitoring/run')
  },
  testNotification() {
    return request.post('/monitoring/test-notification')
  }
}
