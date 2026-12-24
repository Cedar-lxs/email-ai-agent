import assert from 'node:assert/strict'
import test from 'node:test'
import { reviewSummary } from '../src/utils/replyReview.js'
import { getDecisionSummary } from '../src/utils/mailDisplay.js'

test('应用不匹配时，即使模型通过也需核实设备和应用', () => {
  const result = reviewSummary(
    { status: 'passed', model: 'completed', is_current: true, issues: ['application'] },
    false
  )
  assert.equal(result.type, 'warning')
  assert.match(result.details, /设备.*应用/)
})

test('旧邮件不显示复核，编辑中和保存后的修改均不得沿用通过结论', () => {
  const report = { status: 'passed', model: 'completed', is_current: true, issues: [] }
  assert.equal(reviewSummary(undefined, false), null)
  assert.equal(reviewSummary(report, false).type, 'success')
  assert.match(reviewSummary(report, true).title, /已修改/)
  assert.match(reviewSummary({ ...report, is_current: false }, false).title, /已修改/)
})

test('规则复核、模型失败和技术风险均不能显示为模型已通过', () => {
  for (const status of ['rules_only', 'unavailable', 'flagged', 'unknown']) {
    const summary = reviewSummary(
      { status, is_current: true, issues: ['product', 'coverage', 'private-note'] },
      false
    )
    assert.notEqual(summary.type, 'success')
    assert.match(summary.details, /型号/)
    assert.match(summary.details, /遗漏/)
    assert.doesNotMatch(summary.details, /private-note/)
  }
  const summary = getDecisionSummary(
    {
      action: 'draft_ready',
      blocking_reasons: ['reply_review_flagged', 'reply_review_unavailable', 'case_assisted']
    },
    'draft_ready'
  )
  assert.match(summary.reasons.join(' '), /复核.*复核.*案例/)
})
