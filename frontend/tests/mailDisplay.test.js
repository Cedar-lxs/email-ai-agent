import assert from 'node:assert/strict'
import test from 'node:test'
import { formatMailTime, getStatusLabel, getStatusType } from '../src/utils/mailDisplay.js'

test('邮件列表和详情使用统一的审核状态', () => {
  assert.equal(getStatusLabel('draft_ready'), '待审核')
  assert.equal(getStatusType('draft_ready'), 'warning')
  assert.equal(getStatusLabel('replied'), '已发送')
  assert.equal(getStatusType('replied'), 'success')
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
