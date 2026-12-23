// 日期字符串已经是工作台的本地自然日。用 UTC 做日历加减，避免浏览器时区移动起止日。
const DAY = 86400000
// 将自然日映射到 UTC 零点的毫秒时间戳。
const stamp = (day) => Date.parse(day + 'T00:00:00Z')
// 从毫秒时间戳还原 YYYY-MM-DD，供筛选、分组和显示使用。
const iso = (t) => new Date(t).toISOString().slice(0, 10)
// 计算含截止日在内的最近 n 天，空区间表示不限日期。
export const presetRange = (end, n) => (n ? [iso(stamp(end) - (n - 1) * DAY), end] : [])
// 按指定小数位显示占比，分母为零时用破折号表示无可用比例。
export const percent = (part, total, digits = 1) =>
  total ? ((part / total) * 100).toFixed(digits) + '%' : '—'
// 汇总各行代表的邮件数，一行可能包含多封邮件。
export const sum = (rows) => rows.reduce((a, b) => a + b.count, 0)

// 颜色按后端定义的类型顺序分配，切换日期或排名时保持不变。
const palette = [
  '#17665d',
  '#347dce',
  '#8254b8',
  '#cc6b27',
  '#1590a6',
  '#a3486b',
  '#6a7931',
  '#766353',
  '#526599',
  '#927354',
  '#798696'
]
// 按指定字段合并邮件计数，并按数量降序排列。
const by = (rows, key) => {
  const counts = new Map()
  for (const row of rows) counts.set(row[key], (counts.get(row[key]) || 0) + row.count)
  return [...counts].map(([name, count]) => ({ name, count })).sort((a, b) => b.count - a.count)
}

// 先按日期和技术范围计算全局分布，再按用户选择的类型联动明细和转人工分析。
export function aggregate(report, range = [], techOnly = true, chosen = '') {
  const { technical_types: tech, types } = report
  // 指定日期范围时排除缺少日期的记录，两个边界日都计入。
  const dated = report.rows.filter(
    (r) => !range.length || (r.day && r.day >= range[0] && r.day <= range[1])
  )
  const typed = dated.filter((r) => tech.includes(r.type))
  const scope = techOnly ? typed : dated
  const ranked = by(scope, 'type').map((r) => ({
    ...r,
    color: palette[types.indexOf(r.name)] || '#637188'
  }))
  const selected = ranked.find((r) => r.name === chosen)
  // 仅当选定类型在当前范围内仍有数据时才缩小联动范围。
  const activeRows = selected ? scope.filter((r) => r.type === chosen) : scope
  const handed = activeRows.filter((r) => r.status === '转人工')
  // 每种类型保留完整状态分布，另提取表格和导出使用的常见状态计数。
  const details = ranked.map((item) => {
    const rows = scope.filter((r) => r.type === item.name)
    const states = Object.fromEntries(by(rows, 'status').map((s) => [s.name, s.count]))
    return {
      ...item,
      states,
      handed: states['转人工'] || 0,
      replied: states['已回复'] || 0,
      resolved: states['已结案'] || 0,
      drafts: states['待审核'] || 0
    }
  })
  return {
    // 日期范围内的全部来信数与其中的技术售后数。
    total: sum(dated),
    techTotal: sum(typed),
    // scopeTotal 用于计算类型占比，activeTotal 统计联动筛选后的来信数。
    scopeTotal: sum(scope),
    activeTotal: sum(activeRows),
    // 未分类按日期范围统计，缺少日期则按当前联动范围统计。
    unclassified: sum(dated.filter((r) => r.type === '未分类')),
    undated: sum(activeRows.filter((r) => !r.day)),
    // 类型排名和各类型状态明细保留全范围数据，选中类型只影响联动行。
    ranked,
    details,
    selected,
    activeRows,
    // 状态分布覆盖当前选择，原因分布只统计其中转人工的邮件。
    handoffs: sum(handed),
    states: by(activeRows, 'status'),
    reasons: by(handed, 'reason'),
    // 首要技术问题始终按技术售后计算，scopeName 标明当前图表的统计口径。
    topTech: by(typed, 'type')[0],
    scopeName: techOnly ? '技术售后' : '全部来信'
  }
}

// 按最长边递归划分，尽量让两半面积接近。每个叶节点保留真实面积比例。
export function rects(items, w = 550, h = 320, x = 0, y = 0) {
  if (!items.length) return []
  if (items.length === 1) return [{ ...items[0], x, y, w, h }]
  const total = sum(items)
  let split = 1,
    first = items[0].count
  while (
    split < items.length - 1 &&
    Math.abs(first + items[split].count - total / 2) < Math.abs(first - total / 2)
  ) {
    first += items[split].count
    split++
  }
  const a = items.slice(0, split),
    b = items.slice(split),
    k = first / total
  if (w >= h) return [...rects(a, w * k, h, x, y), ...rects(b, w * (1 - k), h, x + w * k, y)]
  return [...rects(a, w, h * k, x, y), ...rects(b, w, h * (1 - k), x, y + h * k)]
}

// 按日、周或月生成连续时间序列，区间内无来信的分组补零。
export function trendSeries(rows, range, grain) {
  const days = rows
    .map((r) => r.day)
    .filter(Boolean)
    .sort()
  if (!days.length) return []
  const left = range[0] || days[0],
    right = range[1] || days.at(-1)
  const start = stamp(left),
    end = stamp(right)
  const index = new Map()
  // 周分组从筛选起始日每七天划分一次，月分组按自然月。
  const bucket = (day) =>
    grain === 'month'
      ? day.slice(0, 7)
      : grain === 'week'
        ? iso(start + Math.floor((stamp(day) - start) / (7 * DAY)) * 7 * DAY)
        : day
  for (const r of rows) {
    if (!r.day || r.day < left || r.day > right) continue
    const key = bucket(r.day)
    index.set(key, (index.get(key) || 0) + r.count)
  }
  const series = []
  for (let d = start; d <= end; ) {
    const key = bucket(iso(d))
    const next =
      grain === 'month'
        ? Date.UTC(new Date(d).getUTCFullYear(), new Date(d).getUTCMonth() + 1, 1)
        : d + (grain === 'week' ? 7 : 1) * DAY
    const until = iso(Math.min(next - DAY, end))
    // key 用于匹配分组，start 和 end 表示实际覆盖的首尾日期。
    series.push({
      key,
      label: grain === 'month' ? key : iso(d).slice(5),
      start: iso(d),
      end: until,
      count: index.get(key) || 0
    })
    d = next
  }
  return series
}

// 生成按类型汇总的 CSV，类型占比和该类型的转人工比例分别计算。
export function exportRows(data) {
  const heads = [
    '类型',
    '来信数',
    '占所选范围',
    '已回复',
    '转人工',
    '待审核',
    '已结案',
    '其余状态',
    '转人工占该类型'
  ]
  const rows = data.details.map((d) => [
    d.name,
    d.count,
    percent(d.count, data.scopeTotal, 2),
    d.replied,
    d.handed,
    d.drafts,
    d.resolved,
    d.count - d.replied - d.handed - d.drafts - d.resolved,
    percent(d.handed, d.count, 2)
  ])
  return [heads, ...rows].map((row) => row.join(',')).join('\r\n')
}
