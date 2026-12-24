// 只为当前状态下可用且有变动的评价构造请求。操作人由后端会话确定。
export function feedbackPayload(mail, detail, code, note) {
  if (!detail || detail.status !== mail.status || note.length > 500) return null
  if (!detail.options.some((item) => item.code === code)) return null
  if (detail.current?.code === code && detail.current.note === note.trim()) return null
  return {
    message_id: mail.messageId, // 关联当前来信，保留编号中的特殊字符。
    status: detail.status, // 核对评价时的邮件处理状态。
    version: detail.version, // 乐观锁版本，首次评价为 0。
    code, // 主要反馈标签。
    note: note.trim() // 选填的内部备注，与邮件正文分开保存。
  }
}
