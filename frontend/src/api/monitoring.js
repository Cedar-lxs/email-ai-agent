import request from '@/utils/request'

// 将告警编号编码成单个路径片段。
const alertPath = (alertId) => encodeURIComponent(String(alertId || ''))

export const monitoringApi = {
  // 读取告警汇总、任务心跳和钉钉通知状态。
  summary() {
    return request.get('/monitoring/summary')
  },
  // 按筛选条件分页查询告警记录。
  alerts(params) {
    return request.get('/monitoring/alerts', { params })
  },
  // 按告警编号查看规则触发依据和通知记录。
  detail(alertId) {
    return request.get(`/monitoring/alerts/${alertPath(alertId)}`)
  },
  // 登记已知悉的告警及原因，故障恢复仍由监控规则判定。
  acknowledge(alertId, reason) {
    return request.post(`/monitoring/alerts/${alertPath(alertId)}/acknowledge`, { reason })
  },
  // 立即评估监控规则，符合通知条件时可能对外发送提醒。只读刷新使用 summary 和 alerts。
  run() {
    return request.post('/monitoring/run')
  },
  // 向已配置的钉钉机器人发送一条真实测试通知。
  testNotification() {
    return request.post('/monitoring/test-notification')
  }
}
