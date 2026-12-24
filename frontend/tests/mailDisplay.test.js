import assert from 'node:assert/strict'
import test from 'node:test'
import {
  getDecisionSummary,
  getProductAppSummary,
  formatMailTime,
  getStatusLabel,
  getStatusType
} from '../src/utils/mailDisplay.js'

test('只按完整应用名标注设备，旧邮件没有应用记录时隐藏该行', () => {
  assert.equal(getProductAppSummary(undefined), null)
  assert.equal(getProductAppSummary({}), null)
  for (const [name, device] of [
    ['Amitres IOT', '交换机'],
    ['Amitres', '摄像头']
  ]) {
    const app = getProductAppSummary({ target: name, mentioned: [name], needs_confirmation: false })
    assert.deepEqual(app, {
      label: name + '（' + device + '）',
      mentioned: '',
      needsConfirmation: false
    })
  }
})

test('应用冲突时单列来信提及的名称，设备不明时保留确认提示', () => {
  const conflict = getProductAppSummary({
    target: 'Amitres IOT',
    mentioned: ['Amitres'],
    needs_confirmation: true
  })
  assert.equal(conflict.label, 'Amitres IOT（交换机）')
  assert.equal(conflict.mentioned, 'Amitres')
  assert.equal(conflict.needsConfirmation, true)
  const unclear = getProductAppSummary({ target: '', mentioned: ['Amitres', 'Amitres IOT'] })
  assert.equal(unclear.label, '')
  assert.equal(unclear.mentioned, 'Amitres、Amitres IOT')
  assert.equal(unclear.needsConfirmation, true)
  assert.deepEqual(
    getDecisionSummary({ blocking_reasons: ['app_confirmation'] }, 'draft_ready').reasons,
    ['需核对设备与应用']
  )
})

test('邮件列表和详情使用统一的审核状态', () => {
  assert.equal(getStatusLabel('prepared'), '准备发送')
  assert.equal(getStatusLabel('sending'), '发送中')
  assert.equal(getDecisionSummary({ action: 'draft_ready' }, 'sending').action, 'sending')
  assert.equal(getStatusLabel('draft_ready'), '待审核')
  assert.equal(getStatusType('draft_ready'), 'warning')
  assert.equal(getStatusLabel('replied'), '已发送')
  assert.equal(getStatusType('replied'), 'success')
})

test('重新起草展示实际审核状态，保留首次转人工原因', () => {
  const original = {
    action: 'escalated',
    blocking_reasons: ['filter_restored'],
    manual_draft: { actor: 'admin' }
  }
  assert.deepEqual(getDecisionSummary(original, 'draft_ready'), {
    action: 'draft_ready',
    reasons: ['从过滤箱恢复']
  })
  assert.equal(getDecisionSummary(original, 'replied').action, 'replied')
  assert.equal(getDecisionSummary(original, 'rejected').action, 'rejected')
  assert.equal(original.action, 'escalated')
})

test('后端新增状态时保留原值', () => {
  assert.equal(getStatusLabel('new_state'), 'new_state')
  assert.equal(getStatusType('new_state'), '')
})

test('列表精确到分钟，详情保留秒，异常日期可追查原值', () => {
  const timestamp = '2026-03-12 14:25:36'
  assert.match(formatMailTime(timestamp), /14:25$/)
  assert.match(formatMailTime(timestamp, true), /14:25:36$/)
  assert.equal(formatMailTime(''), '—')
  assert.equal(formatMailTime('invalid'), 'invalid')
})

test('待确认投递优先显示，并兼容旧版未识别的决策', () => {
  const old = { action: 'unknown', blocking_reasons: ['unknown'] }
  const result = getDecisionSummary(old, 'awaiting_confirmation')
  assert.equal(getStatusLabel(result.action), '待确认发送')
  assert.equal(getStatusType(result.action), 'warning')
  assert.deepEqual(result.reasons, ['SMTP 发送结果待核实'])
  assert.equal(getDecisionSummary(old, 'replied').action, 'replied')
  assert.deepEqual(old.blocking_reasons, ['unknown'])
})

test('人工确认完成后不会继续提示待确认，其他自动决策保持原义', () => {
  const uncertain = { action: 'awaiting_confirmation', blocking_reasons: ['smtp_uncertain'] }
  assert.deepEqual(getDecisionSummary(uncertain, 'replied'), { action: 'replied', reasons: [] })
  assert.equal(getDecisionSummary(uncertain, 'escalated').action, 'escalated')
  assert.equal(
    getStatusLabel(getDecisionSummary({ action: 'auto_sent' }, 'replied').action),
    '已自动发送'
  )
  assert.deepEqual(
    getDecisionSummary({ action: 'draft_ready', blocking_reasons: ['new_reason'] }, 'draft_ready')
      .reasons,
    ['new_reason']
  )
})
