// 唯一允许在审核表单中编辑的单值字段，顺序与页面展示一致。
export const faqFields = [
  { key: 'title', label: '问题标题', limit: 80 },
  { key: 'category', label: '问题分类' },
  { key: 'product_type', label: '适用产品类型', limit: 80 },
  { key: 'keywords', label: '检索关键词', limit: 300 },
  { key: 'standard_question', label: '中文标准问题', limit: 500, rows: 2 },
  { key: 'risk', label: '操作风险', limit: 300, rows: 2 },
  { key: 'english_reply', label: '标准英文回复参考', limit: 4000, rows: 4 }
]

// 四种状态均由服务端决定，只有待复核记录可编辑。
export const faqStatuses = {
  pending: '待复核',
  publishing: '入库中',
  published: '已入库',
  rejected: '已拒绝'
}

// 说明候选的提取依据，不展示原始邮件、结案备注或操作账号。
export const faqOrigins = { feedback: '回复获好评', resolved: '人工结案', manual: '人工提名' }

// 从列表建立独立编辑副本，步骤列表映射为多行输入。
export function faqDraft(row) {
  return { ...row.article, general_steps: row.article.general_steps.join('\n') }
}

// 只有本次修改已复核且所有必填项有实际文字时才允许发布。
export function faqReady(draft, confirmed) {
  return confirmed === true && faqFields.every(({ key }) => Boolean(draft[key]?.trim()))
}

// 限制各项操作提交的内容，特别是拒绝时不提交未保存的编辑。
export function faqPayload(action, row, draft, confirmed) {
  const payload = { version: row.version }
  if (action === 'reject') return payload
  payload.article = Object.fromEntries(faqFields.map(({ key }) => [key, draft[key].trim()]))
  payload.article.general_steps = draft.general_steps
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (action === 'publish') payload.confirmed = faqReady(draft, confirmed)
  return payload
}
