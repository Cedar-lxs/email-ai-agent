// 列表和详情沿用同一套状态名称与标签颜色。未知状态保留后端原值，便于排查。
const statusMap = {
  draft_ready: { label: '待审核', type: 'warning' },
  prepared: { label: '准备发送', type: 'warning' },
  sending: { label: '发送中', type: 'warning' },
  awaiting_confirmation: { label: '待确认发送', type: 'warning' },
  auto_sent: { label: '已自动发送', type: 'success' },
  replied: { label: '已发送', type: 'success' },
  escalated: { label: '转人工', type: 'info' },
  rejected: { label: '已拒绝', type: 'danger' },
  failed: { label: '失败', type: 'danger' },
  pending: { label: '处理中', type: '' },
  skipped_self: { label: '已跳过', type: 'info' }
}

export const getStatusLabel = (status) => statusMap[status]?.label ?? status
export const getStatusType = (status) => statusMap[status]?.type ?? ''

const reasonLabels = {
  recipient_unverified: '收件地址需人工核对',
  smtp_uncertain: 'SMTP 发送结果待核实',
  business_or_high_risk: '业务诉求或风险待审核',
  visual_risk: '图片存在风险信号',
  translation_failed: '翻译失败',
  missing_knowledge: '缺少可靠参考资料',
  reply_generation_failed: '回复生成失败',
  processing_failure: '邮件处理失败',
  semi_auto_mode: '半自动模式',
  intent_not_auto_allowed: '此类问题需人工审核',
  media_processing_error: '媒体处理异常',
  web_search_auto_send_disabled: '联网参考需人工审核',
  attachment_processing_error: '附件处理异常',
  product_conflict: '产品信息存在冲突',
  self_message: '来自本邮箱',
  unknown: '原因未记录'
}

export function getDecisionSummary(decision, status) {
  if (['prepared', 'sending'].includes(status)) return { action: status, reasons: [] }
  // 投递账本同时覆盖人工发送和中断恢复。旧记录中缺失的决策不能据此推断为发送失败。
  const action = decision.action
  if (status === 'awaiting_confirmation') {
    return { action: status, reasons: [reasonLabels.smtp_uncertain] }
  }
  if (
    action === 'awaiting_confirmation' &&
    ['replied', 'escalated', 'draft_ready'].includes(status)
  ) {
    return { action: status, reasons: [] }
  }
  const reasons = (Array.isArray(decision.blocking_reasons) ? decision.blocking_reasons : []).map(
    (reason) => reasonLabels[reason] ?? reason
  )
  return { action: !action || action === 'unknown' ? status : action, reasons }
}

export function formatMailTime(time, showSeconds = false) {
  if (!time) return '—'
  // SQLite 的时间戳以空格分隔日期和时间，转成浏览器可识别的本地时间格式。
  const parsed = new Date(String(time).replace(' ', 'T'))
  if (Number.isNaN(parsed.getTime())) return time
  return parsed.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: showSeconds ? '2-digit' : undefined
  })
}
