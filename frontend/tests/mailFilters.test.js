import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { compileScript, parse } from 'vue/compiler-sfc'
import { useMailFilters } from '../src/utils/mailFilters.js'

// 在 Node 中读取前端组件，不连接应用接口。
const source = (path) => readFileSync(new URL('../src/' + path, import.meta.url), 'utf8')

test('过滤箱入口、规则及找回动作可用，单封恢复不允许触发投递', () => {
  assert.match(source('router/index.js'), /path: '\/filters'/)
  assert.match(source('views/Layout.vue'), /index="\/filters"/)
  const page = source('views/MailFilters.vue')
  for (const label of ['白名单', '黑名单', '关键词', '原件已过期', '恢复'])
    assert.ok(page.includes(label))
  const { descriptor, errors } = parse(page)
  assert.deepEqual(errors, [])
  assert.doesNotThrow(() => compileScript(descriptor, { id: 'filters', inlineTemplate: true }))
  const api = source('api/mailFilters.js')
  assert.match(api, /\/mail-filters\/restore/)
  assert.match(api, /\/mail-filters\/preview/)
  assert.doesNotMatch(page, /v-html/)
  assert.doesNotMatch(api, /approve|resend|retry/)
})

test('搜索快速切换时忽略迟到结果，恢复最后一条后自动回退页码', async () => {
  let release
  const previous = new Promise((resolve) => (release = resolve))
  const api = {
    async list({ page, query }) {
      if (query === 'old') return previous
      return { items: page === 1 ? [{ id: 'current' }] : [], total: 1, rules: [] }
    }
  }
  const { box, refresh } = useMailFilters(api)
  box.query = 'old'
  const pending = refresh(1)
  box.query = 'current'
  await refresh(2)
  release({ items: [{ id: 'old' }], total: 1, rules: [] })
  await pending
  assert.equal(box.page, 1)
  assert.equal(box.items[0].id, 'current')
  assert.equal(box.loading, false)
})

test('重复点击仅提交一次，失败时保留输入并解除锁定', async () => {
  const { box, commit } = useMailFilters({
    list: async () => ({ items: [], total: 0, rules: [] })
  })
  box.query = 'filter'
  let count = 0
  const action = async () => ++count
  await Promise.all([commit(action), commit(action)])
  assert.equal(count, 1)
  await commit(async () => {
    throw new Error('conflict')
  })
  assert.equal(box.query, 'filter')
  assert.equal(box.saving, false)
})
