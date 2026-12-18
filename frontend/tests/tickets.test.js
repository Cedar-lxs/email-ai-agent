import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { compileScript, parse } from 'vue/compiler-sfc'
import { ticketActions, useTicketEditor, useTicketList } from '../src/utils/tickets.js'

const base = { message_id: '<mail/a@test>', status: 'unassigned', assignee: '', version: 0 }
const source = (file) => readFileSync(new URL('../src/' + file, import.meta.url), 'utf8')

test('人工工单页面与邮件详情可互相跳转，菜单和页面路由一致', () => {
  assert.match(source('router/index.js'), /path: '\/tickets'/)
  assert.match(source('views/Layout.vue'), /index="\/tickets"/)
  assert.match(source('views/MailDetail.vue'), /ticket: mail.message_id/)
  const page = source('views/Tickets.vue')
  assert.match(page, /name: 'MailDetail'/)
  assert.match(page, /处理记录/)
  assert.match(page, /24 小时/)
  assert.match(page, /maxlength="200"/)
  assert.match(page, /class="saved-note"/)
  const { descriptor, errors } = parse(page)
  assert.deepEqual(errors, [])
  assert.doesNotThrow(() => compileScript(descriptor, { id: 'test-tickets', inlineTemplate: true }))
})

test('工单接口通过带登录凭据的请求封装访问，不会调用发件接口', () => {
  const api = source('api/tickets.js')
  assert.match(api, /from '@\/utils\/request'/)
  assert.match(api, /message_id: id/)
  assert.match(api, /request.get\('\/tickets'/)
  assert.match(api, /request.post\(.*\/actions/)
  assert.doesNotMatch(api, /approve|resend|\/mails/)
})

test('详情数据与当前工单编号不符时禁止提交', async () => {
  const { editor, loadDetail, canSubmit } = useTicketEditor({ detail: async () => base })
  await loadDetail('/' + base.message_id)
  editor.action = 'claim'
  assert.equal(editor.stale, true)
  assert.equal(canSubmit.value, false)
})
const active = { ...base, status: 'in_progress', assignee: '王经理', version: 1 }
const pending = () => {
  let resolve
  const promise = new Promise((done) => {
    resolve = done
  })
  return { promise, resolve }
}

test('每种处理状态只提供允许执行的操作，已结案仍能备注和重新打开', () => {
  assert.deepEqual(ticketActions('unassigned'), ['claim', 'assign', 'note'])
  assert.deepEqual(ticketActions('in_progress'), ['wait', 'assign', 'resolve', 'note'])
  assert.deepEqual(ticketActions('waiting_customer'), ['resume', 'assign', 'resolve', 'note'])
  assert.deepEqual(ticketActions('resolved'), ['reopen', 'note'])
  assert.deepEqual(ticketActions('unknown'), [])
})

test('提交认领仅携带版本和动作，版本 0 有效，提交期间不能重复提交', async () => {
  const calls = []
  const request = pending()
  const { editor, submit } = useTicketEditor({
    update(id, data) {
      calls.push([id, data])
      return request.promise
    }
  })
  Object.assign(editor, { ticket: base, action: 'claim', assignee: '旧输入' })
  const first = submit()
  assert.equal(await submit(), false)
  request.resolve(active)
  assert.equal(await first, true)
  assert.deepEqual(calls, [[base.message_id, { version: 0, action: 'claim' }]])
  assert.equal(editor.ticket.version, 1)
  assert.equal(editor.action, '')
})

test('负责人姓名和备注需要去掉首尾空白，分配不允许空值和未变更的负责人', async () => {
  const calls = []
  const { editor, submit, canSubmit } = useTicketEditor({
    update(id, data) {
      calls.push(data)
      return { ...active, assignee: data.assignee, version: 2 }
    }
  })
  Object.assign(editor, { ticket: active, action: 'assign', note: '  支持二组  ' })
  for (const name of ['   ', ' 王经理 ', '甲'.repeat(65)]) {
    editor.assignee = name
    assert.equal(canSubmit.value, false)
  }
  editor.assignee = '  周工 '
  assert.equal(await submit(), true)
  assert.deepEqual(calls, [{ action: 'assign', assignee: '周工', note: '支持二组', version: 1 }])
  assert.equal(editor.note, '')
  assert.equal(editor.assignee, '')
})

test('备注、解决和重新打开需要说明，未知动作和过长输入无法提交', () => {
  const { editor, canSubmit } = useTicketEditor({})
  for (const [status, action] of [
    ['resolved', 'reopen'],
    ['in_progress', 'resolve'],
    ['in_progress', 'note']
  ]) {
    Object.assign(editor, { ticket: { ...active, status }, action, note: '  ' })
    assert.equal(canSubmit.value, false)
    editor.note = '已电话联系'
    assert.equal(canSubmit.value, true)
    editor.note = '字'.repeat(1001)
    assert.equal(canSubmit.value, false)
  }
  Object.assign(editor, { action: 'claim', note: '已有负责人' })
  assert.equal(canSubmit.value, false)
})

test('版本冲突或响应不明时先阻止重复提交，重新读取后保留备注并要求再次选择动作', async () => {
  for (const failure of [
    { response: { status: 409 } },
    { response: { status: 503 } },
    new Error('timeout')
  ]) {
    let writes = 0
    const { editor, submit, loadDetail, canSubmit } = useTicketEditor({
      detail: () => ({ ...active, version: 4 }),
      update() {
        writes++
        throw failure
      }
    })
    Object.assign(editor, { ticket: active, action: 'resolve', note: '已确认处理完成' })
    assert.equal(await submit(), false)
    assert.equal(editor.stale, true)
    assert.equal(await submit(), false)
    assert.equal(writes, 1)
    await loadDetail(active.message_id)
    assert.equal(editor.ticket.version, 4)
    assert.equal(editor.note, '已确认处理完成')
    assert.equal(editor.action, '')
    assert.equal(canSubmit.value, false)
  }
})

test('迟到的详情和列表请求无法覆盖最新选择，跨工单清空备注', async () => {
  const slow = pending()
  const api = {
    detail: (id) => (id === 'old' ? slow.promise : { ...base, message_id: id }),
    list: (params) =>
      params.status === 'open' ? slow.promise : { tickets: [active], total: 1, counts: { all: 1 } }
  }
  const { editor, loadDetail } = useTicketEditor(api)
  const { queue, loadPage } = useTicketList(api)
  const earlier = [loadDetail('old'), loadPage()]
  editor.note = '旧备注'
  queue.status = 'in_progress'
  await Promise.all([loadDetail('new'), loadPage()])
  slow.resolve({})
  await Promise.all(earlier)
  assert.equal(editor.ticket.message_id, 'new')
  assert.equal(editor.note, '')
  assert.equal(queue.tickets[0].assignee, '王经理')
})

test('筛选后最后一页清空时回退到有效页，并沿用搜索及负责人条件', async () => {
  const calls = []
  const { queue, loadPage } = useTicketList({
    list: (params) => {
      calls.push(params)
      return { total: 20, counts: { open: 20 }, tickets: params.page === 2 ? [] : [active] }
    }
  })
  Object.assign(queue, { query: '  型号  ', assignee: ' 王经理 ', page: 2 })
  await loadPage()
  assert.deepEqual(
    calls.map((p) => p.page),
    [2, 1]
  )
  assert.deepEqual(calls[1], {
    query: '型号',
    status: 'open',
    assignee: '王经理',
    page: 1,
    page_size: 20
  })
  assert.equal(queue.page, 1)
  assert.equal(queue.tickets.length, 1)
})
