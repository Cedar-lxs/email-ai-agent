import test from 'node:test'
import assert from 'node:assert/strict'
import { faqDraft, faqPayload, faqReady } from '../src/utils/faqCandidates.js'

// 模拟受控的双语知识条目，不依赖页面状态或真实客户数据。
const sample = {
  article: {
    title: 'PoE 供电',
    category: '故障排查',
    product_type: '交换机',
    standard_question: '如何排查 PoE 供电？',
    keywords: 'PoE',
    risk: '先核实供电能力',
    english_reply: 'Check the available power budget.',
    general_steps: ['检查线缆', '核对供电预算']
  },
  version: 3
}

test('复核编辑副本与列表隔离，双向转换步骤时忽略空行', () => {
  const draft = faqDraft(sample)
  assert.equal(draft.general_steps, '检查线缆\n核对供电预算')
  draft.general_steps = '  检查线缆\n\n核对供电预算  '
  assert.deepEqual(faqPayload('save', sample, draft), { article: sample.article, version: 3 })
  assert.deepEqual(sample.article.general_steps, ['检查线缆', '核对供电预算'])
})

test('发布仅在本次明确勾选、必填字段完整时允许，不提交隐含字段', () => {
  const draft = { ...faqDraft(sample), secret: 'private' }
  assert.equal(faqReady(draft, false), false)
  assert.equal(faqReady({ ...draft, title: ' ' }, true), false)
  assert.equal(faqReady(draft, true), true)
  assert.deepEqual(faqPayload('publish', sample, draft, true), {
    version: 3,
    article: sample.article,
    confirmed: true
  })
  assert.equal(faqPayload('publish', sample, draft, 'true').confirmed, false)
  assert.deepEqual(faqPayload('reject', sample, draft, true), { version: 3 })
})
