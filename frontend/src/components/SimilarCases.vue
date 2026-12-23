<template>
  <section class="matches" :class="{ compact }" aria-label="相似历史案例">
    <header v-if="compact" class="panel-header">
      <button type="button" class="trigger" :aria-expanded="expanded" @click="togglePanel">
        <el-icon><Reading /></el-icon>
        相似历史案例
        <el-icon>
          <ArrowUp v-if="expanded" />
          <ArrowDown v-else />
        </el-icon>
      </button>
      <router-link
        v-if="safeCaseLink(messageId)"
        :to="caseLocation(messageId)"
        target="_blank"
        rel="noopener noreferrer"
      >
        更多检索条件
        <el-icon><TopRight /></el-icon>
      </router-link>
    </header>

    <div v-if="expanded" class="panel-body" :aria-busy="state.loading">
      <div v-if="state.loading" class="feedback" role="status">
        <el-icon class="is-loading"><Loading /></el-icon>
        正在检索历史案例…
      </div>
      <div v-else-if="state.error" class="feedback error" role="alert">
        {{ state.error }}
        <button type="button" @click="search">重试</button>
      </div>
      <template v-else-if="state.data">
        <div class="summary" role="status">
          <h2>
            匹配结果
            <span>{{ state.data.total }}</span>
          </h2>
          <span>
            共检索 {{ state.data.pool_size }} 条 · 按相关度展示 {{ state.data.cases.length }} 条
          </span>
        </div>
        <div v-if="!state.data.cases.length" class="feedback">
          {{
            state.data.pool_size
              ? '未匹配到相似案例，试试更短的关键词或放宽类型筛选。'
              : '当前范围没有可用的已回复邮件或已解决工单。'
          }}
        </div>
        <template v-else>
          <p class="notice">
            <el-icon><InfoFilled /></el-icon>
            相似案例可能涉及不同型号。请核对硬件版本、固件和使用环境，避免直接套用历史回复。
          </p>
          <article v-for="(item, index) in state.data.cases" :key="item.message_id" class="case">
            <button
              type="button"
              class="case-heading"
              :aria-expanded="selected === index"
              @click="selected = selected === index ? -1 : index"
            >
              <span class="score">
                <b>{{ item.score }}</b>
                <span>相关度</span>
              </span>
              <span class="identity">
                <span class="meta">
                  <span class="source">
                    {{ item.source === 'resolved' ? '已解决工单' : '已回复邮件' }}
                  </span>
                  <span>{{ item.intent === '故障' ? '故障排查' : item.intent || '未分类' }}</span>
                  <time>{{ formatMailTime(item.closed_at) }}</time>
                </span>
                <strong>{{ item.subject || '（无主题）' }}</strong>
                <span v-if="item.reasons?.length" class="reasons">
                  <span>匹配依据</span>
                  {{ item.reasons.join(' · ') }}
                </span>
              </span>
              <el-icon>
                <ArrowUp v-if="selected === index" />
                <ArrowDown v-else />
              </el-icon>
            </button>

            <div v-if="selected === index" class="expanded">
              <div class="comparison">
                <section>
                  <h3>客户问题</h3>
                  <p>{{ item.problem || '暂无问题摘要' }}</p>
                </section>
                <section class="solution">
                  <h3>{{ item.source === 'resolved' ? '工单结案摘要' : '已发送回复' }}</h3>
                  <p>{{ item.solution || '暂无处理摘要' }}</p>
                </section>
              </div>
              <footer v-if="safeCaseLink(item.message_id)">
                <router-link
                  :to="{ name: 'MailDetail', params: { id: item.message_id } }"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  查看原邮件
                  <el-icon><TopRight /></el-icon>
                </router-link>
                <router-link
                  v-if="item.source === 'resolved'"
                  :to="{ name: 'Tickets', query: { ticket: item.message_id } }"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  查看工单
                  <el-icon><TopRight /></el-icon>
                </router-link>
              </footer>
              <footer v-else>邮件标识异常，无法打开原记录。</footer>
            </div>
          </article>
        </template>
      </template>
    </div>
  </section>
</template>

<script setup>
import { ref, watch } from 'vue'
import { ArrowDown, ArrowUp, InfoFilled, Loading, Reading, TopRight } from '@element-plus/icons-vue'
import { casesApi } from '@/api/cases'
import { caseLocation, safeCaseLink, useCaseSearch } from '@/utils/cases'
import { formatMailTime } from '@/utils/mailDisplay'

const props = defineProps({
  // 审核页采用折叠面板，案例检索页默认展示完整面板。
  compact: Boolean,
  // 审核页按当前邮件标识查询，独立检索页使用父页面提交的筛选参数。
  messageId: { type: String, default: '' },
  params: { type: Object, default: null }
})
// 结果、加载状态和请求序号由当前面板单独维护。
const { state, run, reset } = useCaseSearch(casesApi)
// 面板是否展开，审核页在展开前不发起检索。
const expanded = ref(!props.compact)
// 展开案例的下标，初始展示首项，-1 表示全部收起。
const selected = ref(0)

// 按面板来源选择检索条件，每轮查询默认展开第一条案例。
function search() {
  selected.value = 0
  run(props.compact ? { message_id: props.messageId } : props.params)
}

// 邮件审核页只在首次展开时查询。折叠、查看案例和重试都不接触草稿。
function togglePanel() {
  expanded.value = !expanded.value
  if (expanded.value && !state.data && !state.loading) search()
}

// 切换审核邮件时作废原查询，独立页面收到非空查询条件后再校验并检索。
watch(
  () => [props.params, props.messageId],
  () => {
    if (props.compact) {
      expanded.value = false
      reset()
    } else if (props.params) search()
  },
  { immediate: true }
)
</script>

<style scoped>
.matches {
  --accent: #14715c;
  color: #21343b;
  font-size: 14px;
  overflow-wrap: anywhere;
}
.compact,
.case {
  border: 1px solid #dae5e0;
  border-radius: 10px;
  background: #fff;
  overflow: hidden;
}
.compact {
  margin-bottom: 20px;
}
.compact .panel-body {
  border-top: 1px solid #e3ece8;
  padding: 16px 20px;
}
.panel-header,
.summary,
.meta,
.notice,
.feedback,
footer,
.trigger,
a {
  display: flex;
  align-items: center;
  gap: 8px;
}
.panel-header,
.summary {
  justify-content: space-between;
  flex-wrap: wrap;
}
.panel-header {
  padding: 4px 20px;
}
button {
  cursor: pointer;
  font: inherit;
  color: inherit;
  text-align: left;
  border: none;
  background: transparent;
}
a,
.feedback button {
  color: var(--accent);
  text-decoration: none;
  font-size: 13px;
  gap: 3px;
  font-weight: 600;
}
a:hover,
.feedback button:hover {
  text-decoration: underline;
  text-underline-offset: 3px;
}
.trigger {
  padding: 11px 0;
  font-size: 15px;
  font-weight: 650;
  color: var(--accent);
  flex: 1;
  white-space: nowrap;
}
.trigger .el-icon:first-child {
  font-size: 19px;
}
.summary,
.notice,
.meta,
.reasons,
footer {
  color: #61737c;
  font-size: 13px;
  line-height: 1.6;
}
.summary h2 {
  color: #233b3f;
  font-size: 17px;
}
.summary h2 span {
  color: var(--accent);
  font-variant-numeric: tabular-nums;
}
.notice {
  margin-top: 8px;
  align-items: baseline;
}
.notice .el-icon {
  color: var(--accent);
  flex-shrink: 0;
}
.feedback {
  padding: 30px 12px;
  justify-content: center;
  color: #61737c;
  flex-wrap: wrap;
}
.error {
  color: #a1413d;
}
.case {
  margin-top: 14px;
}
.case-heading {
  display: grid;
  grid-template-columns: 58px minmax(0, 1fr) 18px;
  width: 100%;
  padding: 18px 20px;
  gap: 18px;
  align-items: center;
}
.case-heading:hover {
  background: #f8fbfa;
}
.case-heading:focus-visible {
  outline-offset: -3px;
}
.score {
  display: grid;
  justify-items: center;
  gap: 2px;
  background: #e8f6ee;
  color: #12614e;
  padding: 9px 4px;
  border-radius: 9px;
  font-size: 12px;
}
.score b {
  font-size: 22px;
  font-variant-numeric: tabular-nums;
}
.identity {
  min-width: 0;
}
.meta {
  flex-wrap: wrap;
  font-size: 12px;
  column-gap: 12px;
  row-gap: 4px;
}
.source {
  font-weight: 650;
  color: var(--accent);
}
.identity strong,
.reasons {
  display: block;
  margin-top: 5px;
}
.identity strong {
  font-size: 16px;
  line-height: 1.45;
}
.reasons > span {
  font-weight: 600;
  margin-right: 6px;
}
.expanded {
  padding: 0 20px 15px;
}
.comparison {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px;
}
.comparison section {
  background: #f5f7fa;
  border-radius: 8px;
  padding: 15px 17px;
}
.comparison h3 {
  font-size: 13px;
  color: #536575;
  margin-bottom: 8px;
}
.comparison p {
  white-space: pre-wrap;
  line-height: 1.8;
  max-height: 320px;
  overflow: auto;
}
.comparison .solution {
  background: #f1f8f5;
}
.solution h3 {
  color: var(--accent);
}
footer {
  margin-top: 14px;
  gap: 18px;
  justify-content: flex-end;
}
@media (max-width: 1060px) {
  .comparison {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 620px) {
  .compact .panel-body,
  .case-heading {
    padding: 12px;
  }
  .case-heading {
    grid-template-columns: 48px minmax(0, 1fr) 14px;
    gap: 9px;
    align-items: start;
  }
  .score b {
    font-size: 18px;
  }
  .identity strong {
    font-size: 14px;
  }
  .expanded {
    padding: 0 12px 12px;
  }
  .comparison section {
    padding: 12px;
  }
  .panel-header {
    padding: 6px 12px;
    gap: 4px;
  }
}
</style>
