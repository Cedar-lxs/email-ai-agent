import request from '@/utils/request'

const alertPath = alertId => encodeURIComponent(String(alertId || ''))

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
  run() {
    return request.post('/monitoring/run')
  },
  testNotification() {
    return request.post('/monitoring/test-notification')
  }
}
