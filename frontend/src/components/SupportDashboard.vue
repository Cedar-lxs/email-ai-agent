<template>
  <div class="support" :class="{ offline }">
    <header class="dash-head">
      <div>
        <div class="smallhead">
          <span class="mark"></span>
          技术支持 · 数据概览
        </div>
        <h1>售后分析</h1>
        <p class="muted">
          {{ periodText }}
          <span class="divider">/</span>
          {{ offline ? '离线快照' : '更新于' }} {{ report.generated_at }}
        </p>
      </div>
      <div class="tools">
        <button v-if="!offline" class="plain" :disabled="busy" @click="$emit('refresh')">
          <Refresh />
          刷新
        </button>
        <button v-if="offline" class="plain" @click="print">
          <Printer />
          打印
        </button>
        <button class="primary" :disabled="!model.scopeTotal" @click="download">
          <Download />
          导出 CSV
        </button>
      </div>
    </header>

    <div class="range">
      <div class="switch" aria-label="时间范围">
        <button
          v-for="(label, key) in durations"
          :key="key"
          :aria-pressed="preset === key"
          @click="selectDuration(key)"
        >
          {{ label }}
        </button>
      </div>
      <div class="date-fields">
        <input v-model="from" type="date" aria-label="开始日期" @change="selectCustom" />
        <span>至</span>
        <input v-model="to" type="date" aria-label="结束日期" @change="selectCustom" />
      </div>
    </div>
    <p class="error" v-if="invalid" role="alert">
      请填写完整的日期范围，开始日期不能晚于结束日期。
    </p>
    <template v-else>
      <section aria-label="时间范围内的总览" class="metrics">
        <article v-for="m in metrics" :key="m.name" :style="{ '--tone': m.color }">
          <div class="metric-label">
            {{ m.name }}
            <span><component :is="m.icon" /></span>
          </div>
          <strong>
            {{ m.value }}
            <small v-if="m.unit">{{ m.unit }}</small>
          </strong>
          <p>{{ m.caption }}</p>
        </article>
      </section>

      <div class="scope-bar">
        <div class="labels">
          <h2>类型分布</h2>
          <span>{{ model.scopeTotal }} 封 · {{ model.ranked.length }} 类</span>
        </div>
        <div class="switch" aria-label="占比统计分母">
          <button :aria-pressed="techOnly" @click="setScope(true)">技术售后</button>
          <button :aria-pressed="!techOnly" @click="setScope(false)">全部来信</button>
        </div>
      </div>

      <div v-if="!model.scopeTotal" class="panel empty">
        <DataAnalysis />
        <h3>所选范围暂无{{ techOnly ? '技术售后' : '来信' }}记录</h3>
        <button class="plain" @click="showAll">查看全部来信</button>
      </div>
      <template v-else>
        <section class="panel distribution">
          <div class="left-viz">
            <div class="subhead">
              <h3>类型占比</h3>
              <div class="switch mini">
                <button :aria-pressed="ring" @click="ring = true">环形图</button>
                <button :aria-pressed="!ring" @click="ring = false">饼图</button>
              </div>
            </div>
            <div class="pie-row">
              <div class="donut">
                <svg viewBox="0 0 230 230" role="img" :aria-label="model.scopeName + '占比'">
                  <g
                    v-for="(r, i) in arcs"
                    :key="r.name"
                    class="piece"
                    :class="emphasis(r.name)"
                    @mouseenter="hovered = r.name"
                    @mouseleave="hovered = ''"
                    @click="pick(r.name)"
                  >
                    <path
                      :d="r.d"
                      :fill="r.color"
                      stroke="white"
                      :stroke-width="arcs.length > 1 ? 2 : 0"
                      stroke-linejoin="round"
                    >
                      <title>{{ labelFor(r) }}</title>
                    </path>
                  </g>
                  <circle v-if="ring" cx="115" cy="115" r="73" fill="white" class="hole" />
                </svg>
                <div v-if="ring" class="donut-center">
                  <span>{{ focus?.name || model.scopeName }}</span>
                  <strong>
                    {{ focus ? percent(focus.count, model.scopeTotal) : model.scopeTotal }}
                  </strong>
                  <span>{{ focus ? focus.count + ' 封' : '封邮件' }}</span>
                </div>
              </div>
              <div class="legend">
                <button
                  v-for="r in model.ranked"
                  :key="r.name"
                  @click="pick(r.name)"
                  :aria-pressed="model.selected?.name === r.name"
                  :title="labelFor(r)"
                  @mouseenter="hovered = r.name"
                  @mouseleave="hovered = ''"
                  :class="emphasis(r.name)"
                >
                  <i :style="{ background: r.color }"></i>
                  <span>{{ r.name }}</span>
                  <b>{{ r.count }}</b>
                  <strong>{{ percent(r.count, model.scopeTotal) }}</strong>
                </button>
              </div>
            </div>
          </div>
          <div class="right-viz">
            <div class="subhead">
              <h3>类型层级</h3>
              <div class="switch mini">
                <button :aria-pressed="!tree" @click="tree = false">矩形树图</button>
                <button :aria-pressed="tree" @click="tree = true">层级树</button>
              </div>
            </div>
            <div v-if="!tree" class="treemap" aria-label="面积按邮件数量分配的矩形树图">
              <button
                v-for="t in tiles"
                :key="t.name"
                :style="tileStyle(t)"
                :title="labelFor(t)"
                :aria-label="labelFor(t)"
                :aria-pressed="model.selected?.name === t.name"
                @click="pick(t.name)"
                @mouseenter="hovered = t.name"
                @mouseleave="hovered = ''"
                :class="emphasis(t.name)"
              >
                <span>
                  <b>{{ t.name }}</b>
                  <strong>
                    {{ t.count }}
                    <small>封</small>
                  </strong>
                  <em>{{ percent(t.count, model.scopeTotal) }}</em>
                </span>
              </button>
            </div>
            <div v-else class="branch-tree">
              <div class="root">
                {{ model.scopeName }}
                <b>{{ model.scopeTotal }} 封</b>
              </div>
              <ul>
                <li v-for="r in model.details" :key="r.name">
                  <button
                    class="node"
                    :aria-pressed="model.selected?.name === r.name"
                    @click="pick(r.name)"
                  >
                    <i :style="{ background: r.color }"></i>
                    {{ r.name }}
                    <strong>{{ r.count }} 封</strong>
                    <b>{{ percent(r.count, model.scopeTotal) }}</b>
                  </button>
                  <ul v-if="model.selected?.name === r.name">
                    <li v-for="(n, status) in r.states" :key="status">
                      <div class="leaf">
                        {{ status }}
                        <b>{{ n }} 封 · {{ percent(n, r.count) }}</b>
                      </div>
                    </li>
                  </ul>
                </li>
              </ul>
            </div>
          </div>
          <p class="viz-note">
            <InfoFilled />
            {{
              techOnly
                ? '分母为 8 类技术邮件，不含业务问题、其他和未分类。'
                : '分母为全部有效来信，包含业务问题、其他和未分类。'
            }}点击类型可联动下方图表，再次点击取消。
          </p>
        </section>

        <div class="insight" v-if="insight">
          <TrendCharts />
          <p>{{ insight }}</p>
        </div>
        <div class="scope-bar detail-heading">
          <div class="labels">
            <h2>{{ model.selected?.name || model.scopeName }} · 处理分析</h2>
            <span>{{ model.activeTotal }} 封</span>
          </div>
          <div class="tools" v-if="model.selected">
            <button class="plain" @click="pick('')">
              <Close />
              取消筛选
            </button>
            <a
              v-if="!offline"
              class="plain"
              :href="'/cases?intent=' + encodeURIComponent(model.selected.name)"
            >
              检索历史案例
              <Right />
            </a>
          </div>
        </div>
        <section class="panel trend">
          <div class="subhead">
            <h3>
              来信趋势
              <small>单位 · 封</small>
            </h3>
            <div class="switch mini">
              <button
                v-for="(label, key) in bins"
                :key="key"
                :aria-pressed="grain === key"
                @click="grain = key"
              >
                {{ label }}
              </button>
            </div>
          </div>
          <div v-if="series.length" class="plot-area">
            <div class="ticks" aria-hidden="true">
              <span v-for="n in [4, 3, 2, 1, 0]" :key="n">{{ (ceiling * n) / 4 }}</span>
            </div>
            <div class="scroll">
              <div
                class="columns"
                :style="{ minWidth: series.length * (grain === 'month' ? 76 : 52) + 'px' }"
              >
                <button
                  v-for="s in series"
                  :key="s.key"
                  :title="s.start + ' 至 ' + s.end + ' · ' + s.count + ' 封'"
                  @click="zoom(s)"
                  :aria-label="s.start + ' 至 ' + s.end + ' 共 ' + s.count + ' 封，查看该时段'"
                >
                  <span
                    class="column"
                    :style="{
                      height: (s.count / ceiling) * 100 + '%',
                      background: model.selected?.color || '#237c70'
                    }"
                  >
                    <b>{{ s.count }}</b>
                  </span>
                  <small>{{ s.label }}</small>
                </button>
              </div>
            </div>
          </div>
          <p v-else class="muted">这些邮件缺少可用日期，已保留在总数中。</p>
          <p class="muted">
            按记录日期统计，早期可能为入库日期。{{
              grain === 'week' ? '每 7 天一组。' : ''
            }}首尾时段可能不完整。{{
              model.undated ? '另有 ' + model.undated + ' 封日期不详。' : ''
            }}点击柱形可查看该时段。
          </p>
        </section>

        <div class="twocol">
          <section v-for="g in groups" :key="g.name" class="panel summary">
            <div class="subhead">
              <h3>{{ g.name }}</h3>
              <span>{{ g.total }} 封</span>
            </div>
            <p class="muted">{{ g.tip }}</p>
            <div class="bars">
              <div class="barrow" v-for="(r, i) in g.rows" :key="r.name">
                <span>{{ r.name }}</span>
                <div class="rail">
                  <i
                    :style="{
                      width: (r.count / g.total) * 100 + '%',
                      background: g.colors[i % g.colors.length]
                    }"
                  ></i>
                </div>
                <b>{{ r.count }}</b>
                <span>{{ percent(r.count, g.total) }}</span>
              </div>
              <p v-if="!g.total" class="muted">所选邮件中没有转人工记录。</p>
            </div>
          </section>
        </div>
        <section class="panel breakdown">
          <div class="subhead">
            <h3>类型明细</h3>
            <span>占比按{{ model.scopeName }}计算</span>
          </div>
          <div class="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>售后类型</th>
                  <th>来信</th>
                  <th>占比</th>
                  <th>已回复</th>
                  <th>转人工</th>
                  <th>待审核</th>
                  <th>已结案</th>
                  <th>其余</th>
                  <th>转人工占比</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="r in model.details"
                  :key="r.name"
                  :class="{ active: model.selected?.name === r.name }"
                >
                  <td>
                    <button @click="pick(r.name)">
                      <i :style="{ background: r.color }"></i>
                      {{ r.name }}
                    </button>
                  </td>
                  <td>
                    <b>{{ r.count }}</b>
                  </td>
                  <td>{{ percent(r.count, model.scopeTotal, 2) }}</td>
                  <td>{{ r.replied }}</td>
                  <td>{{ r.handed }}</td>
                  <td>{{ r.drafts }}</td>
                  <td>{{ r.resolved }}</td>
                  <td>{{ r.count - r.replied - r.handed - r.drafts - r.resolved }}</td>
                  <td>{{ percent(r.handed, r.count) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </template>
    </template>
    <footer>
      统计单位为邮件，同一问题的多轮往来可能计为多封。使用系统已有分类，“故障”并入“故障排查”。已排除
      {{ report.excluded }} 封自发或跳过的邮件。{{
        report.fallback_dates
          ? '有 ' + report.fallback_dates + ' 封缺少收件日期，按首次处理日统计。'
          : ''
      }}{{
        report.unknown_dates ? '有 ' + report.unknown_dates + ' 封日期不详，仅计入全时段。' : ''
      }}“转人工”表示邮件处理状态，不能据此判断客户问题是否已解决。百分比经四舍五入。
    </footer>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import {
  Refresh,
  Printer,
  Download,
  InfoFilled,
  TrendCharts,
  Close,
  Right,
  Message,
  DataAnalysis,
  Tools,
  QuestionFilled,
  PieChart
} from '@element-plus/icons-vue'
import {
  aggregate,
  presetRange,
  rects,
  trendSeries,
  exportRows,
  percent,
  sum
} from '../utils/analytics.js'

const props = defineProps({
  // 服务端或离线文件提供的统计快照，包含聚合行、类型清单和统计截止日。
  report: { type: Object, required: true },
  // offline 隐藏联网刷新操作，busy 表示父页面正在拉取新快照。
  offline: Boolean,
  busy: Boolean
})
// 在线刷新由父页面发起请求，组件只负责筛选和展示快照。
defineEmits(['refresh'])
// 相对日期以报表截止日为基准，和用户打开页面的日期无关。
const durations = { all: '全时段', d7: '近 7 天', d30: '近 30 天', d90: '近 90 天' }
// 趋势图时间分组的可选粒度。
const bins = { month: '按月', week: '按周', day: '按日' }
// 当前预设和实际起止日期，首尾两天都纳入统计。
const preset = ref('all'),
  from = ref(''),
  to = ref(''),
  // 默认仅分析技术售后，关闭后包含全部来信。
  techOnly = ref(true),
  // chosen 控制点击后的联动筛选，hovered 仅临时高亮。
  chosen = ref(''),
  hovered = ref('')
// 趋势分组粒度、环形图或饼图、层级树或矩形树图的显示选择。
const grain = ref('month'),
  ring = ref(true),
  tree = ref(false)
// 查找有数据的首尾自然日，所有记录均无日期时使用报表截止日。
const limits = computed(() => {
  const dates = props.report.rows
    .map((r) => r.day)
    .filter(Boolean)
    .sort()
  return [dates[0] || props.report.as_of, dates.at(-1) || props.report.as_of]
})
// 按预设调整日期和趋势粒度，重置上一次选中的类型。
function selectDuration(key) {
  preset.value = key
  const [a, b] =
    key === 'all' ? limits.value : presetRange(props.report.as_of, Number(key.slice(1)))
  from.value = a
  to.value = b
  grain.value = key === 'd7' ? 'day' : key === 'all' ? 'month' : 'week'
  chosen.value = ''
  hovered.value = ''
}
// 快照更新时重新计算预设日期，保留手动指定的范围。
watch(
  () => props.report,
  () => {
    if (preset.value !== 'custom') selectDuration(preset.value)
  },
  { immediate: true }
)
// 自定义日期变化后按时间跨度选择趋势图粒度。
function selectCustom() {
  preset.value = 'custom'
  chosen.value = ''
  hovered.value = ''
  const n = (Date.parse(to.value) - Date.parse(from.value)) / 86400000
  grain.value = n < 21 ? 'day' : n < 95 ? 'week' : 'month'
}
// 恢复全时段和全部来信，清除当前类型选择。
function showAll() {
  selectDuration('all')
  setScope(false)
}
// 切换技术售后与全部来信范围，清除类型筛选和悬停高亮。
function setScope(tech) {
  techOnly.value = tech
  chosen.value = ''
  hovered.value = ''
}
// 起止日期必须完整，允许只查看同一天。
const invalid = computed(() => !from.value || !to.value || from.value > to.value)
// 全时段传空数组，避免日期缺失的记录被聚合函数排除。
const range = computed(() => (preset.value === 'all' ? [] : [from.value, to.value]))
// 生成当前报表的日期说明，无有效区间时显示选择提示。
const periodText = computed(() => (invalid.value ? '自定义日期' : from.value + ' 至 ' + to.value))
// 各图表和导出共用一次聚合，保持同一组筛选条件。
const model = computed(() => aggregate(props.report, range.value, techOnly.value, chosen.value))
// 概览卡片按日期统计，类型选择只联动下方明细。
const metrics = computed(() => {
  const m = model.value
  return [
    {
      name: '全部来信',
      value: m.total,
      unit: '封',
      caption: '统计期内有效邮件',
      icon: Message,
      color: '#4169b2'
    },
    {
      name: '技术售后',
      value: m.techTotal,
      unit: '封',
      caption: m.total ? '占全部来信 ' + percent(m.techTotal, m.total) : '暂无来信',
      icon: Tools,
      color: '#167568'
    },
    {
      name: '首要技术问题',
      value: m.topTech?.name || '—',
      caption: m.topTech
        ? m.topTech.count + ' 封 · 占技术类 ' + percent(m.topTech.count, m.techTotal)
        : '暂无技术记录',
      icon: PieChart,
      color: '#7952ac'
    },
    {
      name: '未分类',
      value: m.unclassified,
      unit: '封',
      caption: m.total ? '占全部来信 ' + percent(m.unclassified, m.total) : '暂无来信',
      icon: QuestionFilled,
      color: '#b15d23'
    }
  ]
})
// 处理状态按当前范围内的邮件数计算，转人工原因只以转人工数为分母。
const groups = computed(() => [
  {
    name: '处理状态',
    tip: '显示当前状态，已回复不代表已解决。',
    total: model.value.activeTotal,
    rows: model.value.states,
    colors: ['#197568', '#4077bc', '#d78b40', '#8c9db3', '#8059b8']
  },
  {
    name: '转人工原因',
    tip: '按每封邮件首个阻断原因统计，历史复核单独列出。',
    total: model.value.handoffs,
    rows: model.value.reasons,
    colors: ['#4077bc', '#5f95cf', '#86afdb', '#698391', '#a3b8c6']
  }
])
// 概括主要类型的占比，未分类达到全部来信的 20% 时提示复核。
const insight = computed(() => {
  const m = model.value,
    top = m.ranked.slice(0, 4)
  if (!top.length) return ''
  const pieces = []
  if (top.length < m.ranked.length)
    pieces.push(
      '前四类共 ' +
        sum(top) +
        ' 封，占' +
        m.scopeName +
        '的 ' +
        percent(sum(top), m.scopeTotal, 2) +
        '。'
    )
  else
    pieces.push(
      top[0].name +
        '最多，共 ' +
        top[0].count +
        ' 封，占' +
        m.scopeName +
        '的 ' +
        percent(top[0].count, m.scopeTotal) +
        '。'
    )
  if (m.total > 0 && m.unclassified / m.total >= 0.2)
    pieces.push(
      '未分类来信占 ' + percent(m.unclassified, m.total) + '，建议先复核分类再判断需求变化。'
    )
  else if (m.ranked.length > 4)
    pieces.push('可优先根据“' + top[0].name + '”和“' + top[1].name + '”的常见问题补充 FAQ。')
  return pieces.join(' ')
})
// 悬停时优先突出临时目标，移开后恢复用户选中的类型。
const focus = computed(
  () => model.value.ranked.find((r) => r.name === hovered.value) || model.value.selected
)
// 为同类型图形和图例生成高亮或淡化样式。
function emphasis(name) {
  return { dim: !!focus.value && focus.value.name !== name, marked: focus.value?.name === name }
}
// 用所选统计范围的总数计算图形标签中的类型占比。
function labelFor(row) {
  return row.name + ' · ' + row.count + ' 封 · ' + percent(row.count, model.value.scopeTotal, 2)
}
// 再次单击同一类型取消筛选。
function pick(name) {
  chosen.value = chosen.value === name ? '' : name
}
// 将选定趋势分组的首尾日期设为自定义范围，按日查看变化。
function zoom(s) {
  from.value = s.start
  to.value = s.end
  preset.value = 'custom'
  grain.value = 'day'
}
// 按各类型的邮件量划分矩形树图面积。
const tiles = computed(() => rects(model.value.ranked))
// 将 550 × 320 布局坐标换算为容器百分比，使树图随容器缩放。
function tileStyle(t) {
  return {
    left: (t.x / 550) * 100 + '%',
    top: (t.y / 320) * 100 + '%',
    width: (t.w / 550) * 100 + '%',
    height: (t.h / 320) * 100 + '%',
    '--tile': t.color
  }
}
// 从正上方开始按占比累加扇形角度，饼图和环形图共用路径。
const arcs = computed(() => {
  let a = -Math.PI / 2
  // 把弧度换算为 SVG 中的圆周坐标，圆心为 (115, 115)，半径为 108。
  function xy(theta) {
    return 115 + 108 * Math.cos(theta) + ' ' + (115 + 108 * Math.sin(theta))
  }
  return model.value.ranked.map((r) => {
    const start = a,
      angle = (2 * Math.PI * r.count) / model.value.scopeTotal
    a += angle
    const d =
      'M 115 115 L ' +
      xy(start) +
      ' A 108 108 0 ' +
      (angle > Math.PI ? 1 : 0) +
      ' 1 ' +
      xy(Math.min(a, start + 2 * Math.PI - 0.000001)) +
      ' Z'
    return { ...r, d }
  })
})
// 按选中的日期和类型生成趋势序列，空时间段保留零值。
const series = computed(() => trendSeries(model.value.activeRows, range.value, grain.value))
// 按峰值向上取整纵轴上限，保证四个等距刻度都对应整数封邮件。
const ceiling = computed(() => {
  const peak = series.value.reduce((v, i) => Math.max(i.count, v), 1)
  const step = peak > 200 ? 25 : peak > 40 ? 5 : 1
  return Math.ceil(peak / (4 * step)) * step * 4
})
// 导出当前统计范围的类型明细，在 UTF-8 文本开头添加 BOM 便于表格软件识别。
function download() {
  const a = document.createElement('a')
  a.href = URL.createObjectURL(
    new Blob(['\uFEFF' + exportRows(model.value)], { type: 'text/csv;charset=utf-8' })
  )
  a.download = '售后类型-' + model.value.scopeName + '-' + from.value + '-' + to.value + '.csv'
  a.click()
  setTimeout(() => URL.revokeObjectURL(a.href), 2000)
}
// 打开浏览器打印对话框，供离线报表打印或保存为 PDF。
function print() {
  window.print()
}
</script>

<style scoped>
.support {
  --ink: #14283c;
  --muted: #617489;
  --line: #dfe6ec;
  --accent: #12695c;
  --tint: #eaf4f1;
  container-type: inline-size;
  color: var(--ink);
  font:
    14px/1.5 'Segoe UI',
    'Microsoft YaHei',
    sans-serif;
  font-variant-numeric: tabular-nums;
  max-width: 1536px;
  margin: auto;
}
.support.offline {
  max-width: 1350px;
  padding: 32px 44px 40px;
}
.support :is(p, h1, h2, h3, ul) {
  margin: 0;
}
.support * {
  box-sizing: border-box;
}
.support button,
.support input,
.support a {
  font: inherit;
  color: inherit;
  cursor: pointer;
}
.support button,
.support a {
  background: none;
  border: none;
  padding: 0;
  text-decoration: none;
}
.support button:focus-visible,
.support a:focus-visible {
  outline: 3px solid #3285c6;
  outline-offset: 2px;
  z-index: 2;
}
.support button:disabled {
  opacity: 0.55;
  cursor: default;
}
.support :is(h1, h2, h3) {
  font-weight: 650;
  letter-spacing: -0.02em;
}
.support h1 {
  font-size: 29px;
  margin: 3px 0 1px;
}
.support h2 {
  font-size: 19px;
}
.support h3 {
  font-size: 16px;
}
.support .muted,
.support footer {
  color: var(--muted);
  font-size: 12px;
  line-height: 1.8;
}
.smallhead,
.labels,
.tools,
.range,
.dash-head,
.date-fields,
.subhead,
.scope-bar,
.switch,
.metric-label,
.support .plain,
.support .primary,
.viz-note,
.insight {
  display: flex;
  align-items: center;
  gap: 10px;
}
.range,
.dash-head,
.subhead,
.scope-bar,
.metric-label {
  justify-content: space-between;
}
.smallhead {
  color: var(--accent);
  font-size: 12px;
  letter-spacing: 1.5px;
  font-weight: 650;
  gap: 7px;
}
.mark {
  width: 15px;
  height: 13px;
  background:
    linear-gradient(to top, #1e887c 100%, transparent 0) left bottom / 3px 6px no-repeat,
    linear-gradient(#1e887c, #1e887c) center bottom / 3px 13px no-repeat,
    linear-gradient(#1e887c, #1e887c) right bottom / 3px 9px no-repeat;
}
.divider {
  padding: 0 11px;
  color: #acb9c4;
}
.support .plain,
.support .primary {
  border-radius: 7px;
  font-size: 13px;
  font-weight: 550;
  border: 1px solid #d3dde4;
  background: white;
  padding: 8px 13px;
  gap: 6px;
  white-space: nowrap;
}
.support .primary {
  background: #14675d;
  border-color: #14675d;
  color: white;
}
.support .plain:hover {
  background: #f1faf8;
  color: var(--accent);
}
.support .primary:hover {
  background: #0f554d;
}
.tools svg,
.insight svg,
.viz-note svg {
  width: 16px;
  height: 16px;
  flex: none;
}
.range {
  margin: 21px 0 16px;
}
.switch {
  background: #e8edf3;
  gap: 2px;
  padding: 3px;
  border-radius: 8px;
}
.switch button {
  font-size: 13px;
  color: #536678;
  white-space: nowrap;
  font-weight: 550;
  padding: 6px 13px;
  border-radius: 6px;
}
.switch button:hover {
  color: #123d4a;
}
.switch button[aria-pressed='true'] {
  background: white;
  color: var(--accent);
  box-shadow: 0 1px 3px #1827381a;
}
.date-fields {
  color: var(--muted);
  font-size: 12px;
  gap: 7px;
}
.date-fields input {
  background: white;
  font-size: 13px;
  border: 1px solid #d8e1e8;
  min-width: 0;
  border-radius: 6px;
  padding: 7px 10px;
  color: #30465b;
}
.error {
  background: #fff1e4;
  color: #963d16;
  padding: 12px;
  border-radius: 6px;
}
.panel,
.metrics article {
  background: white;
  border: 1px solid var(--line);
  border-radius: 13px;
  box-shadow: 0 2px 4px #1b395004;
  min-width: 0;
}
.metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 14px;
}
.metrics article {
  padding: 13px 18px 16px;
}
.metric-label {
  color: #4c6177;
  font-size: 13px;
}
.metric-label span {
  display: grid;
  place-items: center;
  border-radius: 9px;
  width: 30px;
  height: 30px;
  background: color-mix(in srgb, var(--tone) 10%, white);
  color: var(--tone);
}
.metric-label svg {
  width: 17px;
  height: 17px;
}
.metrics strong {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 27px;
  line-height: 1.6;
  font-weight: 675;
  letter-spacing: -0.025em;
}
.metrics small,
.metrics p {
  color: var(--muted);
  font-size: 12px;
  font-weight: 400;
}
.metrics article:nth-child(3) strong {
  font-size: 22px;
  min-height: 43px;
  line-height: 43px;
}
.scope-bar {
  margin: 26px 0 13px;
  flex-wrap: wrap;
}
.labels span,
.subhead > span,
.subhead small {
  font-size: 12px;
  color: var(--muted);
  font-weight: 400;
  letter-spacing: 0;
}
.distribution {
  display: grid;
  grid-template-columns: 1.1fr 1fr;
  align-items: stretch;
}
.left-viz,
.right-viz {
  padding: 20px 23px;
  min-width: 0;
}
.right-viz {
  border-left: 1px solid var(--line);
  display: flex;
  flex-direction: column;
}
.mini {
  background: #f0f3f7;
}
.mini button {
  padding: 3px 10px;
  font-size: 12px;
}
.subhead {
  flex-wrap: wrap;
  min-height: 31px;
}
.pie-row {
  display: grid;
  align-items: center;
  grid-template-columns: minmax(140px, 1fr) minmax(208px, 1.1fr);
  gap: clamp(8px, 1.6cqw, 24px);
  margin-top: 14px;
  min-height: 296px;
}
.donut {
  position: relative;
  max-width: 260px;
  width: 100%;
  justify-self: center;
  aspect-ratio: 1;
  container-type: inline-size;
}
.donut svg {
  display: block;
  width: 100%;
}
.piece {
  cursor: pointer;
  transition: opacity 0.16s;
}
.dim {
  opacity: 0.45;
}
.hole,
.donut-center {
  pointer-events: none;
}
.donut-center {
  position: absolute;
  inset: 0;
  display: flex;
  justify-content: center;
  align-items: center;
  flex-direction: column;
  font-size: clamp(10px, 6cqw, 14px);
  color: var(--muted);
}
.donut-center strong {
  font-size: clamp(16px, 13cqw, 32px);
  font-weight: 670;
  color: var(--ink);
}
.legend {
  display: grid;
  gap: 2px;
}
.legend button {
  min-height: 34px;
  display: grid;
  align-items: center;
  grid-template-columns: 9px 1fr 28px 52px;
  gap: 7px;
  border-radius: 6px;
  text-align: left;
  padding: 3px 5px;
  font-size: 13px;
}
.legend i,
.node i,
td i {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 3px;
  flex-shrink: 0;
}
.legend strong,
.legend b {
  text-align: right;
  font-weight: 630;
}
.legend b {
  color: var(--muted);
  font-weight: 450;
}
.legend button.marked,
.legend button:hover,
.branch-tree button:hover,
.branch-tree button[aria-pressed='true'],
tr.active {
  background: #eff6f5;
}
.treemap {
  position: relative;
  min-height: 296px;
  margin-top: 15px;
  flex: 1;
  border-radius: 9px;
  overflow: hidden;
}
.treemap button {
  position: absolute;
  container-type: size;
  display: flex;
  background: var(--tile);
  border: 1.5px solid white;
  align-items: stretch;
  text-align: left;
  color: white;
  transition: opacity 0.15s;
  overflow: hidden;
}
.treemap button:focus-visible {
  outline-offset: -4px;
  outline-color: white;
}
.treemap button > span {
  display: flex;
  flex-direction: column;
  justify-content: center;
  width: 100%;
  height: 100%;
  gap: min(6cqh, 5px);
  padding: min(9cqw, 16px, 8cqh);
}
.treemap b {
  display: block;
  font-size: clamp(11px, min(10cqw, 18cqh), 18px);
  line-height: 1.22;
  font-weight: 550;
}
.treemap strong {
  font-size: clamp(12px, min(19cqw, 24cqh), 32px);
  line-height: 1.1;
  font-weight: 660;
}
.treemap small,
.treemap em {
  font-size: 12px;
  font-weight: 400;
  font-style: normal;
  color: #fffe;
}
@container (height < 88px) or (width < 102px) {
  .treemap em {
    display: none;
  }
  .treemap button > span {
    padding: 4px 6px;
  }
  .treemap b {
    font-size: 11px;
  }
}
@container (height < 52px) or (width < 70px) {
  .treemap b,
  .treemap small {
    display: none;
  }
  .treemap strong {
    text-align: center;
  }
  .treemap button > span {
    padding: 0;
  }
}
.branch-tree {
  margin-top: 14px;
  max-height: 408px;
  overflow: auto;
  padding-right: 5px;
  font-size: 13px;
}
.root {
  display: inline-flex;
  align-items: center;
  gap: 12px;
  padding: 6px 12px;
  border-radius: 6px;
  background: var(--tint);
  color: var(--accent);
}
.branch-tree ul {
  list-style: none;
  padding-left: 20px;
}
.branch-tree li {
  position: relative;
  border-left: 1px solid #cddadf;
  padding: 4px 0 0 16px;
}
.branch-tree li:before {
  content: '';
  position: absolute;
  top: 20px;
  left: 0;
  width: 14px;
  border-top: 1px solid #cddadf;
}
.branch-tree .node,
.leaf {
  display: flex;
  align-items: center;
  width: 100%;
  gap: 8px;
  min-height: 32px;
  padding: 4px 7px 4px 8px;
  border-radius: 5px;
  color: var(--ink);
}
.branch-tree b {
  margin-left: auto;
  text-align: right;
}
.node strong {
  color: var(--muted);
  font-weight: 450;
}
.distribution .viz-note {
  grid-column: 1/-1;
  font-size: 12px;
  color: #5b7083;
  line-height: 1.6;
  border-top: 1px solid var(--line);
  padding: 12px 22px;
}
.insight {
  background: #e8f3f0;
  color: #195f54;
  font-size: 13px;
  padding: 12px 18px;
  border-radius: 9px;
  margin: 14px 0;
  line-height: 1.7;
}
.trend,
.breakdown,
.summary {
  padding: 19px 23px;
}
.plot-area {
  display: flex;
  height: 203px;
  gap: 12px;
  font-size: 11px;
  color: #6a7d91;
  margin-top: 2px;
}
.ticks {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  text-align: right;
  padding: 19px 0 31px;
}
.scroll {
  flex: 1;
  overflow-x: auto;
  padding: 27px 0 39px;
  min-width: 0;
}
.columns {
  display: flex;
  width: 100%;
  height: 100%;
  background: repeating-linear-gradient(to top, #e4eaef 0 1px, transparent 1px 25%);
  border-top: 1px solid #e4eaef;
}
.columns button {
  flex: 1;
  display: flex;
  align-items: end;
  position: relative;
  justify-content: center;
}
.columns button:hover {
  background: #ecf5f684;
}
.column {
  position: relative;
  width: 54%;
  max-width: 61px;
  border-radius: 4px 4px 0 0;
}
.column b {
  position: absolute;
  top: -21px;
  left: 50%;
  transform: translateX(-50%);
  color: var(--ink);
  font-size: 12px;
}
.columns small {
  position: absolute;
  bottom: -21px;
  font-size: 11px;
}
.twocol {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 15px;
  margin: 15px 0;
}
.bars {
  display: grid;
  gap: 15px;
  margin: 16px 0 4px;
}
.barrow {
  display: grid;
  grid-template-columns: 112px 1fr 30px 47px;
  gap: 10px;
  align-items: center;
  font-size: 13px;
}
.barrow b,
.barrow span:last-child {
  text-align: right;
}
.barrow span:last-child {
  color: var(--muted);
}
.rail {
  height: 9px;
  background: #eff3f6;
  border-radius: 3px;
  overflow: hidden;
}
.rail i {
  height: 100%;
  display: block;
  border-radius: 3px;
}
.table-scroll {
  overflow-x: auto;
  margin-top: 10px;
}
table {
  border-collapse: collapse;
  font-size: 13px;
  text-align: right;
  width: 100%;
  white-space: nowrap;
}
th,
td {
  padding: 12px;
  border-bottom: 1px solid #ebeff3;
}
th {
  font-weight: 500;
  color: var(--muted);
  background: #f6f8fa;
}
th:first-child,
td:first-child {
  text-align: left;
}
td button:hover {
  color: var(--accent);
  text-decoration: underline;
}
td i {
  margin-right: 8px;
}
.empty {
  display: grid;
  justify-items: center;
  gap: 14px;
  padding: 45px;
}
.empty svg {
  width: 38px;
  color: #8299ae;
}
.support footer {
  margin-top: 20px;
}
@container (max-width:1010px) {
  .distribution {
    grid-template-columns: 1fr;
  }
  .right-viz {
    border-left: 0;
    border-top: 1px solid var(--line);
  }
  .pie-row {
    grid-template-columns: 1fr 1fr;
    gap: 6%;
    min-height: 0;
  }
  .treemap {
    min-height: 320px;
  }
  .legend button {
    grid-template-columns: 9px 1fr 50px 65px;
  }
  .metrics {
    gap: 8px;
  }
  .metrics article {
    padding: 12px;
  }
  .barrow {
    gap: 6px;
    grid-template-columns: 99px 1fr 26px 42px;
    font-size: 12px;
  }
}
@container (max-width:730px) {
  .twocol {
    grid-template-columns: 1fr;
  }
  .range,
  .dash-head {
    flex-wrap: wrap;
    align-items: flex-start;
  }
  .metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .pie-row {
    gap: 14px;
    grid-template-columns: 1fr minmax(204px, 1fr);
  }
  .legend button {
    grid-template-columns: 8px 1fr 26px 46px;
    gap: 6px;
  }
  .left-viz,
  .right-viz,
  .trend,
  .summary,
  .breakdown {
    padding: 16px;
  }
  .date-fields {
    width: 100%;
  }
  .date-fields input {
    flex: 1;
  }
}
@container (max-width:470px) {
  .pie-row {
    grid-template-columns: 1fr;
  }
  .donut {
    max-width: 210px;
  }
  .treemap {
    min-height: 340px;
  }
  .switch button {
    padding: 5px 8px;
    font-size: 12px;
  }
  .date-fields input {
    padding: 6px 4px;
    font-size: 12px;
  }
  .metrics strong {
    font-size: 22px;
  }
  .metrics article:nth-child(3) strong {
    font-size: 18px;
    line-height: 36px;
    min-height: 36px;
  }
  .metric-label span {
    width: 22px;
    height: 22px;
  }
  .metrics p {
    font-size: 11px;
  }
  .legend button {
    min-height: 30px;
  }
  .support .plain,
  .support .primary {
    padding: 7px 10px;
  }
  .labels {
    flex-wrap: wrap;
  }
}
@media (max-width: 760px) {
  .support.offline {
    padding: 18px 12px;
  }
}
@media print {
  .support {
    print-color-adjust: exact;
    -webkit-print-color-adjust: exact;
  }
  .support.offline {
    padding: 0;
  }
  .tools,
  .range,
  .switch {
    display: none;
  }
  .panel,
  .metrics,
  .distribution > div {
    break-inside: avoid;
  }
  .table-scroll,
  .scroll {
    overflow: visible;
  }
  .columns {
    min-width: 0 !important;
  }
  .dim {
    opacity: 1;
  }
}
</style>
