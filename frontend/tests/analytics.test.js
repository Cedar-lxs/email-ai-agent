import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { compileScript, parse } from 'vue/compiler-sfc'
import {
  aggregate,
  presetRange,
  rects,
  trendSeries,
  exportRows,
  percent
} from '../src/utils/analytics.js'

const report = {
  as_of: '2026-12-18',
  types: ['故障排查', '网络连接', '业务问题', '未分类'],
  technical_types: ['故障排查', '网络连接'],
  rows: [
    { day: '2026-11-18', type: '故障排查', count: 3, status: '已回复', reason: '' },
    { day: '2026-11-19', type: '故障排查', count: 4, status: '转人工', reason: '翻译失败' },
    { day: '2026-12-18', type: '网络连接', count: 2, status: '已回复', reason: '' },
    { day: '2026-12-18', type: '业务问题', count: 1, status: '转人工', reason: '业务或风险需核实' },
    { day: null, type: '未分类', count: 5, status: '转人工', reason: '原因未记录' }
  ]
}
test('按日包含首尾，按技术、全部与单类型联动切换，分母不混用', () => {
  assert.deepEqual(presetRange(report.as_of, 30), ['2026-11-19', '2026-12-18'])
  const overall = aggregate(report, [], false)
  assert.equal(overall.total, 15)
  assert.equal(overall.techTotal, 9)
  assert.equal(overall.undated, 5)
  assert.equal(overall.scopeTotal, 15)
  const tech = aggregate(report, presetRange(report.as_of, 30), true, '故障排查')
  assert.equal(tech.total, 7)
  assert.equal(tech.scopeTotal, 6)
  assert.equal(tech.activeTotal, 4)
  assert.equal(tech.ranked[0].name, '故障排查')
  assert.equal(tech.ranked[0].count, 4)
  assert.equal(tech.reasons[0].count, 4)
  assert.equal(tech.states[0].name, '转人工')
  assert.equal(tech.handoffs, 4)
  assert.match(exportRows(tech), /66.67%/)
  assert.doesNotMatch(exportRows(tech), /业务问题/)
})
test('无数据、无技术类、未知日期均不虚构百分比', () => {
  const data = aggregate(report, ['2020-01-01', '2020-01-31'], true)
  assert.equal(data.total, 0)
  assert.equal(percent(1, 0), '—')
  assert.deepEqual(rects([]), [])
  assert.equal(aggregate(report, [], true).undated, 0)
  assert.deepEqual(aggregate({ ...report, rows: [] }, [], false).ranked, [])
})
test('按月、按周、按日分箱不会丢月末，连续空白日补零', () => {
  const range = ['2026-11-19', '2026-12-18']
  const data = aggregate(report, range, false)
  for (const grain of ['day', 'week', 'month']) {
    const seq = trendSeries(data.activeRows, range, grain)
    assert.equal(
      seq.reduce((n, d) => n + d.count, 0),
      7
    )
  }
  assert.equal(trendSeries(data.activeRows, range, 'day').length, 30)
  assert.deepEqual(
    trendSeries(data.activeRows, range, 'month').map((x) => x.count),
    [4, 3]
  )
  assert.equal(
    trendSeries(report.rows, [], 'month').reduce((n, d) => n + d.count, 0),
    10
  )
})
test('树图块不重叠且面积与频数等比', () => {
  for (const [w, h] of [
    [620, 320],
    [320, 400]
  ]) {
    const list = [212, 61, 47, 46, 39, 29, 12, 9].map((count, i) => ({ name: String(i), count }))
    const tiles = rects(list, w, h)
    assert.equal(tiles.length, list.length)
    for (const [i, t] of tiles.entries()) {
      assert.ok(t.x >= 0 && t.y >= 0 && t.x + t.w <= w + 0.0001 && t.y + t.h <= h + 0.0001)
      assert.ok(Math.abs((t.w * t.h) / (w * h) - t.count / 455) < 1e-8)
      for (const b of tiles.slice(i + 1)) {
        const overlap =
          Math.max(0, Math.min(t.x + t.w, b.x + b.w) - Math.max(t.x, b.x)) *
          Math.max(0, Math.min(t.y + t.h, b.y + b.h) - Math.max(t.y, b.y))
        assert.ok(overlap < 0.0001)
      }
    }
  }
})
test('工作台和独立报告共用同一个分析组件', () => {
  const file = readFileSync(
    new URL('../src/components/SupportDashboard.vue', import.meta.url),
    'utf8'
  )
  const { descriptor, errors } = parse(file)
  assert.deepEqual(errors, [])
  assert.doesNotThrow(() => compileScript(descriptor, { id: 'analytics', inlineTemplate: true }))
  for (const name of ['矩形树图', '层级树', '转人工原因', '全部来信', '技术售后', 'CSV'])
    assert.ok(file.includes(name))
})
