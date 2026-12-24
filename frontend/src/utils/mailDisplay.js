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

// 将状态码转换为审核页面显示的名称。
export const getStatusLabel = (status) => statusMap[status]?.label ?? status
// 返回 Element Plus 标签类型，未映射时沿用默认样式。
export const getStatusType = (status) => statusMap[status]?.type ?? ''

// 将决策记录中的阻断原因转换为审核人可核对的说明。
const reasonLabels = {
  recipient_unverified: '收件地址需人工核对',
  filter_restored: '从过滤箱恢复',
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
  app_confirmation: '需核对设备与应用',
  reply_review_flagged: '回复复核发现风险',
  reply_review_unavailable: '模型复核未完成',
  case_assisted: '已参考历史案例，需人工确认',
  self_message: '来自本邮箱',
  unknown: '原因未记录'
}

// 按完整名称匹配产品线，避免将 Amitres IOT 识别为摄像头应用。
const appDevices = new Map([
  ['Amitres IOT', '交换机'],
  ['Amitres', '摄像头']
])

// 展示起草时的应用判断，仅在名称不一致或设备未明确时额外列出来信提及的应用。
export function getProductAppSummary(record) {
  if (typeof record?.target !== 'string') return null
  const device = appDevices.get(record.target)
  const names = Array.isArray(record.mentioned)
    ? record.mentioned.filter((name) => appDevices.has(name))
    : []
  const mismatch = names.some((name) => name !== record.target)
  return {
    label: device ? record.target + '（' + device + '）' : '', // 根据应用判断显示产品线，不推断型号兼容性
    mentioned: mismatch ? names.join('、') : '', // 保留客户原先提及的应用名
    needsConfirmation: !device || mismatch || record.needs_confirmation === true // 判断不明或有冲突时提示审核员
  }
}

// 合并初始决策和最新投递状态，避免已处理的待确认记录继续提示发送风险。
export function getDecisionSummary(decision, status) {
  if (['prepared', 'sending'].includes(status)) return { action: status, reasons: [] }
  // 投递账本同时覆盖人工发送和中断恢复。旧记录中缺失的决策不能据此推断为发送失败。
  const action = decision.manual_draft ? status : decision.action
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

// 按本地时间显示邮件日期，详情页可额外显示秒数，无法解析时保留原值。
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
