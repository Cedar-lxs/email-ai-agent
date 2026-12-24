import assert from 'node:assert/strict'
import test from 'node:test'
import { feedbackPayload } from '../src/utils/feedback.js'

// 页面当前正在核对的邮件和已有反馈，真实 API 同时提供允许选择的标签。
const mail = { messageId: '/first+mail', status: 'draft_ready' }
const detail = {
  version: 2,
  status: mail.status,
  current: { code: 'partial', note: '检查型号' },
  options: [{ code: 'partial' }, { code: 'correct' }]
}

test('评价仅提交邮件标识、审核时的状态、最新版本、选择的标签和修剪后的备注', () => {
  assert.deepEqual(feedbackPayload(mail, detail, 'correct', ' 已核对 '), {
    message_id: mail.messageId,
    status: 'draft_ready',
    version: 2,
    code: 'correct',
    note: '已核对'
  })
  const fresh = { ...detail, current: null, version: 0 }
  assert.equal(feedbackPayload(mail, fresh, 'correct', '').version, 0)
})

test('状态已变化、无可选标签、意见无变化或备注过长时不允许提交', () => {
  assert.equal(feedbackPayload(mail, null, 'correct', ''), null)
  assert.equal(feedbackPayload({ ...mail, status: 'escalated' }, detail, 'correct', ''), null)
  assert.equal(feedbackPayload(mail, detail, 'partial', ' 检查型号 '), null)
  assert.equal(feedbackPayload(mail, detail, 'unknown', ''), null)
  assert.equal(feedbackPayload(mail, detail, 'partial', '字'.repeat(501)), null)
})
