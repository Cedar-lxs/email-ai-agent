// 只展示已约定的审核提示，避免把任意模型输出当成可信结论。
const issues = new Map([
  ['product', '核对产品型号'],
  ['application', '核对设备与应用名称是否匹配'],
  ['version', '核对硬件和固件版本'],
  ['capabilities', '确认设备支持所述功能'],
  ['parameters', '核实技术参数和单位'],
  ['grounding', '核实步骤、结论和链接的出处'],
  ['coverage', '检查是否遗漏客户问题'],
  ['commercial', '检查业务承诺'],
  ['safety', '确认高风险操作是否适用']
])

// 根据复核状态和正文版本生成提示，服务器与编辑器任一方发现变更即取消通过标记。
export function reviewSummary(report, edited) {
  if (!report) return null
  const current = report.is_current === true && !edited // 仅原文可以沿用原来的判断
  const details = (report.issues || []).map((key) => issues.get(key)).filter(Boolean)
  if (report.model === 'unavailable') details.push('模型复核未完成，请逐项核实')
  const explanation = details.join('、')
  if (!current) {
    return {
      type: 'warning',
      title: '正文已修改，原复核结论不适用于当前内容',
      details: explanation ? '原稿提示 · ' + explanation : ''
    }
  }
  if (report.status === 'flagged' || details.length) {
    return { type: 'warning', title: '回复需要人工核对', details: explanation }
  }
  if (report.status === 'passed' && report.model === 'completed') {
    return { type: 'success', title: '回复复核未发现问题', details: '已完成本地规则和模型检查' }
  }
  if (report.status === 'rules_only') {
    return { type: 'info', title: '本地规则未发现问题', details: '未启用模型复核' }
  }
  return { type: 'warning', title: '复核结果不完整，请人工核对', details: '' }
}
