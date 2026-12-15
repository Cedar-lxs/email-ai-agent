// 列表和详情沿用同一套状态名称与标签颜色。未知状态保留后端原值，便于排查。
const statusMap = {
  draft_ready: { label: '待审核', type: 'warning' },
  replied: { label: '已发送', type: 'success' },
  escalated: { label: '转人工', type: 'info' },
  rejected: { label: '已拒绝', type: 'danger' },
  failed: { label: '失败', type: 'danger' },
  pending: { label: '处理中', type: '' },
  skipped_self: { label: '已跳过', type: 'info' }
}

export const getStatusLabel = (status) => statusMap[status]?.label ?? status
export const getStatusType = (status) => statusMap[status]?.type ?? ''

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
