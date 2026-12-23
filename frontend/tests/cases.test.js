import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { compileScript, parse } from 'vue/compiler-sfc'
import { createMemoryHistory, createRouter } from 'vue-router'
import {
  caseIntents,
  caseLocation,
  caseRouteParams,
  caseParams,
  safeCaseLink,
  useCaseSearch
} from '../src/utils/cases.js'

const source = (file) => readFileSync(new URL('../src/' + file, import.meta.url), 'utf8')
const result = (id) => ({ cases: [{ message_id: id }], total: 1, pool_size: 16 })

test('关键词、源邮件均可独立检索，组合时保留来源并统一故障类型', () => {
  assert.deepEqual(caseParams({ q: ' PoE 供电 ' }), { q: 'PoE 供电', limit: 5 })
  assert.deepEqual(caseParams({ message_id: '<a@test>' }), { message_id: '<a@test>', limit: 5 })
  assert.deepEqual(caseParams({ q: ' SFP ', message_id: 'id', limit: 20, intent: '故障' }), {
    q: 'SFP',
    message_id: 'id',
    limit: 20,
    intent: '故障排查'
  })
  assert.equal(caseIntents.length, 11)
  for (const intent of caseIntents) assert.equal(caseParams({ q: 'switch', intent }).intent, intent)
})

test('空白、重复 ID、异常长度或类型、非法限额不发起搜索', async () => {
  let requests = 0
  const { state, run } = useCaseSearch({
    search() {
      requests++
    }
  })
  for (const invalid of [
    {},
    { q: '  ' },
    { q: 'a'.repeat(201) },
    { message_id: ['a', 'b'] },
    { message_id: 'b'.repeat(4097) },
    { message_id: '<bad\nid>' },
    { q: 'test', intent: '未知条件' },
    { q: 'id', limit: 21 },
    { q: 'id', limit: 0 }
  ]) {
    await run(invalid)
    assert.ok(state.error)
    assert.equal(state.loading, false)
  }
  assert.equal(requests, 0)
})

test('特殊字符通过 JSON 原样提交，链接仍能找到原始邮件和工单', () => {
  const id = '<part+1/a%?b=#&@example.org>'
  const params = caseParams({ message_id: id, q: 'PoE+ & 防环路' })
  assert.deepEqual(JSON.parse(JSON.stringify(params)), {
    message_id: id,
    q: 'PoE+ & 防环路',
    limit: 5
  })
  assert.ok(safeCaseLink(id))
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { name: 'MailDetail', path: '/mails/:id', component: {} },
      { name: 'Tickets', path: '/tickets', component: {} },
      { name: 'Cases', path: '/cases', component: {} }
    ]
  })
  const roundTrip = (to) => router.resolve(router.resolve(to).href)
  assert.equal(roundTrip({ name: 'MailDetail', params: { id } }).params.id, id)
  assert.equal(roundTrip({ name: 'Tickets', query: { ticket: id } }).query.ticket, id)
  const url = new URL(router.resolve(caseLocation(id)).href, 'https://example.invalid')
  assert.equal(url.pathname + url.search, '/cases')
  assert.ok(url.hash)
  assert.equal(caseRouteParams(router.resolve(url.pathname + url.hash)).message_id, id)
  for (const key of ['<a%3Ax@x>', '<a%23@example.org>', '<用户+中%25#&@售后.test>']) {
    assert.equal(caseRouteParams(roundTrip(caseLocation(key))).message_id, key)
  }
  assert.throws(() => caseParams(caseRouteParams({ hash: '#message_id=invalid%' })), /来源邮件/)
  assert.equal(
    caseRouteParams(roundTrip({ name: 'Cases', query: { message_id: id } })).message_id,
    id
  )
  assert.equal(
    caseRouteParams(roundTrip({ ...caseLocation(id), query: { message_id: 'legacy' } })).message_id,
    id
  )
})

test('分析页只传售后类型时预选类型，等待输入关键词后才发起检索', () => {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ name: 'Cases', path: '/cases', component: {} }]
  })
  const params = caseRouteParams(router.resolve('/cases?intent=' + encodeURIComponent('故障排查')))
  assert.equal(params.intent, '故障排查')
  assert.equal(params.message_id, undefined)
  assert.throws(() => caseParams(params), /关键词/)
  assert.deepEqual(caseParams({ ...params, q: 'PoE' }), { intent: '故障排查', q: 'PoE', limit: 5 })
  assert.equal(caseRouteParams({ query: { intent: '故障' } }).intent, '故障排查')
  assert.equal(caseRouteParams({ query: { intent: ['故障', '安装配置'] } }).intent, '')
  assert.equal(caseRouteParams({ query: { intent: '无效类型' } }).intent, '')
})

test('危险路径不能用于打开案例详情，正常邮件 ID 可以使用', () => {
  for (const id of [
    '',
    '..',
    '.',
    null,
    '/abc',
    'a/../b',
    'a\\b',
    '../evil',
    'http://a',
    'javascript:evil',
    '%2e%2e',
    '%252e%252e',
    '%2f..%2f',
    'a\r\nb',
    '\ud800'
  ]) {
    assert.equal(safeCaseLink(id), false, String(id))
  }
  assert.equal(safeCaseLink('<ABC-2026.1@example.org>'), true)
})

test('先发后到的消息不覆盖新结果，清空后等待中的结果失效', async () => {
  let resolve
  const delayed = new Promise((done) => {
    resolve = done
  })
  const { state, run, reset } = useCaseSearch({
    search: ({ q }) => (q === 'fast' ? result(q) : delayed)
  })
  const first = run({ q: 'old' })
  await run({ q: 'fast' })
  resolve(result('old'))
  await first
  assert.equal(state.data.cases[0].message_id, 'fast')
  const late = run({ q: 'old' })
  reset()
  await late
  assert.equal(state.data, null)
  assert.equal(state.error, '')
  assert.equal(state.loading, false)
})

test('检索异常与空结果分开显示，重试不回显异常中的客户数据', async () => {
  let failed = true
  const { state, run } = useCaseSearch({
    search() {
      if (failed) throw new Error('private@mail.example')
      return { cases: [], pool_size: 2, total: 0 }
    }
  })
  await run({ q: 'SFP' })
  assert.ok(state.error)
  assert.doesNotMatch(state.error, /private/)
  assert.equal(state.data, null)
  failed = false
  await run({ q: 'SFP' })
  assert.equal(state.error, '')
  assert.equal(state.data.total, 0)
})

test('详情只读展示已回复和已结案案例，原文不作为 HTML 解析，不调用发送接口', () => {
  const api = source('api/cases.js')
  assert.match(api, /request.post\('\/cases\/search', params\)/)
  assert.doesNotMatch(api, /request\.(get|put|delete|patch)/)
  const panel = source('components/SimilarCases.vue')
  assert.match(panel, /相似历史案例/)
  assert.match(panel, /已发送回复/)
  assert.match(panel, /工单结案/)
  assert.match(panel, /safeCaseLink/)
  assert.match(panel, /caseLocation\(messageId\)/)
  assert.match(source('views/Cases.vue'), /caseRouteParams\(route\)/)
  assert.doesNotMatch(panel, /v-html|saveDraft|approve|dangerouslyUseHTMLString/)
  assert.match(source('views/MailDetail.vue'), /<SimilarCases/)
  for (const file of ['views/Cases.vue', 'views/MailDetail.vue', 'components/SimilarCases.vue']) {
    const { descriptor, errors } = parse(source(file))
    assert.deepEqual(errors, [])
    assert.doesNotThrow(() => compileScript(descriptor, { id: 'test-cases', inlineTemplate: true }))
  }
})
