<template>
  <div class="tickets-page">
    <header class="page-header">
      <div>
        <span class="eyebrow">SUPPORT TICKETS</span>
        <h1>人工工单</h1>
      </div>
      <el-button :icon="Refresh" :loading="queue.loading" @click="loadPage()">刷新</el-button>
    </header>

    <section class="queue" aria-label="转人工邮件">
      <div class="filters" role="group" aria-label="按工单状态筛选">
        <button
          v-for="(label, key) in statuses"
          :key="key"
          type="button"
          :aria-pressed="queue.status === key"
          :class="{ urgent: key === 'overdue' }"
          @click="filterBy(key)"
        >
          {{ label }}
          <strong>{{ queue.counts[key] ?? '—' }}</strong>
        </button>
      </div>

      <form class="search" @submit.prevent="loadPage(1)">
        <el-input
          v-model="queue.query"
          :prefix-icon="Search"
          maxlength="200"
          placeholder="搜索主题、发件人或邮件 ID"
          aria-label="工单关键词"
          clearable
          @clear="loadPage(1)"
        />
        <el-input
          v-model="queue.assignee"
          placeholder="负责人全名"
          aria-label="负责人全名"
          maxlength="64"
          clearable
          @clear="loadPage(1)"
        />
        <el-button type="primary" native-type="submit">查询</el-button>
      </form>
      <p class="hint">
        超时指待认领或处理中超过 24 小时。处理历史工单前，请先核对原邮箱的已发送记录。
      </p>
      <el-alert v-if="queue.error" :title="queue.error" type="error" :closable="false" show-icon />
      <div v-else v-loading="queue.loading" class="ticket-list" :aria-busy="queue.loading">
        <div class="row labels" aria-hidden="true">
          <span>客户邮件</span>
          <span>工单状态</span>
          <span>负责人</span>
          <span>最近更新</span>
          <span>操作</span>
        </div>
        <button
          v-for="item in queue.tickets"
          :key="item.message_id"
          type="button"
          class="row ticket"
          @click="openTicket(item.message_id)"
        >
          <span class="identity">
            <strong :title="item.subject">{{ item.subject || '（无主题）' }}</strong>
            <span>{{ item.sender || '未知发件人' }}</span>
          </span>
          <span class="tags">
            <el-tag :type="tagType[item.status]" size="small">{{ statuses[item.status] }}</el-tag>
            <el-tag v-if="item.overdue" type="danger" size="small">超时</el-tag>
          </span>
          <span class="owner" :title="item.assignee">
            <span class="mobile-only">负责人　</span>
            {{ item.assignee || '未分配' }}
          </span>
          <span class="date">{{ formatMailTime(item.updated_at) }}</span>
          <span class="link">
            查看
            <el-icon><ArrowRight /></el-icon>
          </span>
        </button>
        <el-empty
          v-if="!queue.loading && !queue.tickets.length"
          description="当前条件下没有工单"
          :image-size="80"
        />
      </div>
      <footer>
        <el-pagination
          :current-page="queue.page"
          :page-size="queue.pageSize"
          :total="queue.total"
          :pager-count="5"
          layout="total, prev, pager, next"
          @current-change="loadPage"
        />
      </footer>
    </section>

    <el-drawer
      :model-value="!!ticketId"
      size="min(610px, 100%)"
      title="工单详情"
      :before-close="closeTicket"
      destroy-on-close
    >
      <div class="detail" v-loading="editor.loading">
        <el-alert v-if="editor.error" type="warning" :closable="false" :title="editor.error">
          <el-button v-if="editor.stale" link type="primary" @click="reloadTicket">
            重新读取工单
          </el-button>
        </el-alert>
        <template v-if="ticket">
          <div class="detail-meta">
            <el-tag :type="tagType[ticket.status]">{{ statuses[ticket.status] }}</el-tag>
            <el-tag v-if="ticket.overdue" type="danger">已超时</el-tag>
            <router-link
              v-if="canLinkMail(ticket.message_id)"
              class="link"
              :to="{ name: 'MailDetail', params: { id: ticket.message_id } }"
              target="_blank"
              rel="noopener noreferrer"
            >
              查看原邮件
              <el-icon><TopRight /></el-icon>
            </router-link>
            <span v-else>请按邮件编号在原邮箱核对</span>
          </div>
          <h2>{{ ticket.subject || '（无主题）' }}</h2>
          <p class="sender">{{ ticket.sender || '未知发件人' }}</p>
          <dl>
            <div>
              <dt>负责人</dt>
              <dd>{{ ticket.assignee || '未分配' }}</dd>
            </div>
            <div>
              <dt>创建时间</dt>
              <dd>{{ formatMailTime(ticket.created_at) }}</dd>
            </div>
            <div v-if="ticket.status === 'resolved'">
              <dt>解决时间</dt>
              <dd>{{ formatMailTime(ticket.resolved_at) }}</dd>
            </div>
            <div v-else>
              <dt>最近更新</dt>
              <dd>{{ formatMailTime(ticket.updated_at) }}</dd>
            </div>
          </dl>

          <section class="workflow" aria-label="处理工单">
            <h3>处理工单</h3>
            <p>操作仅更新工单记录，不会向客户发信。</p>
            <div class="actions">
              <el-button
                v-for="action in ticketActions(ticket.status)"
                :key="action"
                :type="editor.action === action ? 'primary' : 'default'"
                :aria-pressed="editor.action === action"
                :disabled="editor.loading || editor.saving || editor.stale"
                @click="editor.action = action"
              >
                {{ action === 'assign' && ticket.assignee ? '改派负责人' : actionLabels[action] }}
              </el-button>
            </div>
            <template v-if="editor.action">
              <template v-if="editor.action === 'assign'">
                <label for="ticket-owner">负责人姓名</label>
                <el-input
                  v-model="editor.assignee"
                  id="ticket-owner"
                  :disabled="editor.saving || editor.stale"
                  maxlength="64"
                  placeholder="登记负责人姓名，不会自动通知对方"
                />
              </template>
              <label for="ticket-note">
                处理备注{{ requiresNote(editor.action) ? '（必填）' : '（选填）' }}
              </label>
              <el-input
                v-model="editor.note"
                id="ticket-note"
                type="textarea"
                :rows="3"
                :placeholder="noteHints[editor.action] || '记录本次处理情况及跟进事项'"
                :readonly="editor.saving || editor.stale"
                maxlength="1000"
                show-word-limit
              />
              <el-button
                class="submit"
                type="primary"
                :loading="editor.saving"
                :disabled="!canSubmit"
                @click="saveAction"
              >
                确认{{ actionLabels[editor.action] }}
              </el-button>
            </template>
            <template v-else-if="editor.note || editor.assignee">
              <p>已保留输入，请核对记录后重新选择操作。</p>
              <p v-if="editor.assignee">拟分配给 {{ editor.assignee }}</p>
              <p v-if="editor.note" class="saved-note">{{ editor.note }}</p>
            </template>
          </section>

          <section aria-label="工单处理记录">
            <h3>处理记录</h3>
            <el-timeline v-if="ticket.history?.length" class="history">
              <el-timeline-item
                v-for="(entry, index) in ticket.history"
                :key="index"
                :timestamp="formatMailTime(entry.created_at, true)"
                placement="top"
                :type="index === 0 ? 'primary' : 'info'"
                hollow
              >
                <strong>
                  {{ entry.actor }} · {{ actionLabels[entry.action] || entry.action }}
                </strong>
                <div class="history-status">
                  <span v-if="entry.from_status !== entry.to_status">
                    {{ statuses[entry.from_status] }} →
                  </span>
                  {{ statuses[entry.to_status] }}
                  <span v-if="entry.assignee">· 负责人 {{ entry.assignee }}</span>
                </div>
                <p v-if="entry.note">{{ entry.note }}</p>
              </el-timeline-item>
            </el-timeline>
            <p v-else class="sender">暂无处理记录</p>
          </section>
        </template>
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { computed, onMounted, watch } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowRight, Refresh, Search, TopRight } from '@element-plus/icons-vue'
import { ticketsApi } from '@/api/tickets'
import { formatMailTime } from '@/utils/mailDisplay'
import { ticketActions, requiresNote, useTicketEditor, useTicketList } from '@/utils/tickets'

const router = useRouter()
const route = useRoute()
// 队列筛选包含具体工单状态，以及未解决、已超时等跨状态范围。
const statuses = {
  open: '未解决',
  unassigned: '待认领',
  in_progress: '处理中',
  waiting_customer: '等待客户',
  resolved: '已解决',
  all: '全部',
  overdue: '已超时'
}
// 工单状态对应的标签颜色，仅用于显示。
const tagType = {
  unassigned: 'warning',
  in_progress: 'primary',
  waiting_customer: 'info',
  resolved: 'success'
}
// 操作代码用于请求提交，中文名称用于按钮和历史记录。
const actionLabels = {
  claim: '认领',
  assign: '分配负责人',
  wait: '等待客户',
  resume: '继续处理',
  resolve: '标为已解决',
  reopen: '重新打开',
  note: '添加备注'
}
// 根据当前动作提示需要记录的跟进信息。
const noteHints = {
  resolve: '记录解决方案或结案依据',
  reopen: '说明需要重新跟进的原因',
  wait: '记录需要客户补充的信息'
}

// 队列负责筛选和分页，详情编辑器单独维护工单版本与未提交内容。
const { queue, loadPage } = useTicketList(ticketsApi)
const { editor, loadDetail, canSubmit, submit } = useTicketEditor(ticketsApi)
// 当前已读入的工单，加载完成前可能为空。
const ticket = computed(() => editor.ticket)
// 路由使用来源邮件标识打开对应抽屉，缺少标识时关闭。
const ticketId = computed(() => (typeof route.query.ticket === 'string' ? route.query.ticket : ''))
// 排除空路径段和相对目录，避免跳到错误的邮件详情。
const canLinkMail = (id) =>
  typeof id === 'string' && id.split('/').every((part) => part && part !== '.' && part !== '..')

// 切换工单状态后从第一页加载。
function filterBy(status) {
  queue.status = status
  loadPage(1)
}

// 将选中工单写入地址，便于重新打开同一条记录。
const openTicket = (id) => router.replace({ name: 'Tickets', query: { ticket: id } })
// 移除工单参数并保留在队列页面。
const closeTicket = () => router.replace({ name: 'Tickets' })
// 同时重新读取当前工单和队列，便于核对并发修改。
const reloadTicket = () => Promise.all([loadDetail(ticketId.value), loadPage()])

// 提交成功后同步列表中的工单状态和计数。
async function saveAction() {
  if (await submit()) {
    ElMessage.success('工单已更新')
    await loadPage()
  }
}

// 抽屉与邮件详情共享同一条工单链接。路由返回、关闭抽屉和切换菜单均保护未提交的输入。
async function mayLeave() {
  if (editor.saving) return false
  if (!editor.note.trim() && !editor.assignee.trim()) return true
  return ElMessageBox.confirm('未提交的输入将丢失，确认离开工单？', '尚未保存', {
    confirmButtonText: '离开',
    cancelButtonText: '继续填写',
    type: 'warning'
  }).then(
    () => true,
    () => false
  )
}
onBeforeRouteLeave((to) => to.name === 'Login' || mayLeave())
onBeforeRouteUpdate((to, from) => to.query.ticket === from.query.ticket || mayLeave())
watch(ticketId, loadDetail, { immediate: true })
onMounted(() => loadPage())
</script>

<style scoped>
.tickets-page {
  max-width: 1600px;
  color: #182230;
}
.page-header,
.detail-meta,
.actions,
.tags,
.link,
.filters,
footer {
  display: flex;
  align-items: center;
  gap: 8px;
}
.page-header {
  justify-content: space-between;
  margin-bottom: 22px;
}
.eyebrow {
  font-size: 11px;
  font-weight: 800;
  color: #2563eb;
  letter-spacing: 0.14em;
}
h1 {
  margin-top: 5px;
  font-size: 28px;
}
.queue {
  border: 1px solid #dfe5ed;
  border-radius: 10px;
  background: white;
  overflow: hidden;
}
button {
  cursor: pointer;
  font: inherit;
}
.filters,
.actions {
  flex-wrap: wrap;
}
.filters {
  padding: 16px 18px;
  gap: 4px;
  border-bottom: 1px solid #e7ebf1;
}
.filters button {
  padding: 8px 10px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: #536278;
  font-size: 14px;
}
.filters strong {
  margin-left: 4px;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}
.filters .urgent {
  color: #b9452b;
}
.filters button:hover,
.ticket:hover,
.ticket:focus-visible {
  background: #f5f8fe;
}
.filters button[aria-pressed='true'] {
  background: #e8f1ff;
  color: #1f5bc4;
  font-weight: 600;
}
.search {
  display: grid;
  grid-template-columns: minmax(220px, 400px) minmax(140px, 200px) auto;
  justify-content: start;
  gap: 10px;
  padding: 18px 20px 10px;
}
.hint,
.workflow p,
.sender,
.history-status,
.date {
  color: #66758a;
  font-size: 13px;
  line-height: 1.6;
}
.hint {
  padding: 0 20px 16px;
}
.ticket-list,
.detail {
  min-height: 190px;
}
.row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 120px minmax(95px, 14%) 144px 56px;
  gap: 12px;
  align-items: center;
  padding: 14px 20px;
  border: 0;
  border-top: 1px solid #edf0f4;
  color: #344257;
  font-size: 14px;
}
.labels {
  background: #f8fafd;
  color: #536278;
  font-weight: 600;
  font-size: 13px;
}
.ticket {
  width: 100%;
  background: white;
  text-align: left;
}
.identity,
.owner {
  min-width: 0;
}
.identity strong,
.identity span,
.owner {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.identity strong {
  color: #182230;
  font-weight: 600;
}
.identity span {
  font-size: 13px;
  color: #65758b;
  margin-top: 5px;
}
.link {
  gap: 3px;
  color: #1f5bc4;
  text-decoration: none;
  font-size: 14px;
}
.mobile-only {
  display: none;
}
footer {
  justify-content: flex-end;
  overflow: auto;
  padding: 16px;
  border-top: 1px solid #e7ebf1;
}
.detail {
  overflow-wrap: anywhere;
}
.detail-meta {
  margin: 4px 0 14px;
}
.detail-meta .link {
  margin-left: auto;
}
h2 {
  font-size: 19px;
  line-height: 1.5;
}
h3 {
  font-size: 16px;
}
.sender,
.history-status,
.workflow p {
  margin-top: 6px;
}
dl {
  display: grid;
  grid-template-columns: 1fr 1fr 1fr;
  gap: 12px;
  margin: 18px 0;
  font-size: 13px;
}
dt {
  color: #66758a;
  margin-bottom: 6px;
}
.workflow {
  padding: 16px;
  border: 1px solid #dfe5ed;
  background: #f8fafd;
  border-radius: 8px;
  margin-bottom: 22px;
}
.actions,
.submit {
  margin-top: 14px;
}
.actions .el-button {
  margin: 0;
}
label {
  display: block;
  font-weight: 600;
  font-size: 14px;
  margin: 14px 0 7px;
}
.history {
  margin-top: 16px;
  padding-left: 4px;
}
.saved-note,
.history p {
  white-space: pre-wrap;
  margin-top: 6px;
  line-height: 1.6;
}
@media (max-width: 1050px) {
  .labels {
    display: none;
  }
  .ticket {
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 8px;
  }
  .mobile-only {
    display: inline;
  }
  .tags,
  .date {
    justify-self: end;
  }
  .link {
    grid-column: 1/-1;
  }
}
@media (max-width: 760px) {
  .search {
    grid-template-columns: minmax(0, 1fr) auto;
  }
  .search > :first-child {
    grid-column: 1/-1;
  }
  .ticket {
    grid-template-columns: minmax(0, 1fr) auto;
  }
  .identity,
  .tags,
  .owner {
    grid-column: 1/-1;
    justify-self: stretch;
  }
  .link {
    grid-column: auto;
    justify-self: end;
  }
  .date {
    justify-self: start;
  }
  .filters {
    padding: 10px;
  }
  .search,
  .hint,
  .row {
    padding-inline: 14px;
  }
  h1 {
    font-size: 24px;
  }
  dl {
    grid-template-columns: 1fr 1fr;
  }
  footer {
    justify-content: flex-start;
    padding: 10px;
  }
}
</style>
