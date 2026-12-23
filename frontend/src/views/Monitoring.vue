<template>
  <div class="monitoring-page">
    <header class="page-header">
      <div>
        <span class="eyebrow">SYSTEM HEALTH</span>
        <h1>运行监控</h1>
      </div>
      <div class="header-actions">
        <el-tooltip content="刷新" placement="bottom">
          <el-button :icon="Refresh" circle :loading="loading" @click="refreshAll" />
        </el-tooltip>
        <el-button :icon="VideoPlay" :loading="running" @click="runNow">立即检查</el-button>
        <el-button :icon="Bell" :loading="testing" :disabled="!canTest" @click="sendTest">
          测试通知
        </el-button>
      </div>
    </header>

    <el-alert
      v-if="summary.dingtalk && !channelConfigured"
      :title="summary.enabled === false ? '运行监控已停用' : '钉钉通知尚未配置'"
      type="warning"
      show-icon
      :closable="false"
      class="channel-alert"
    />
    <el-alert
      v-else-if="channelConfigured"
      :title="
        summary.dingtalk.mail_notifications_enabled ? '新增邮件提醒已启用' : '新增邮件提醒未启用'
      "
      :description="
        summary.dingtalk.mail_notifications_enabled
          ? '仅推送新邮件、待审核和转人工的数量。新增人工工单超过 24 小时未跟进时也只提醒数量，不包含客户信息。'
          : '钉钉通道已配置，当前仅用于运行告警。'
      "
      type="info"
      show-icon
      :closable="false"
      class="channel-alert"
    />
    <el-alert
      v-if="loadError"
      :title="loadError"
      type="error"
      show-icon
      :closable="false"
      class="channel-alert"
    />

    <section class="health-strip" aria-label="组件运行状态">
      <div class="health-item">
        <span class="status-dot" :class="heartbeatClass(summary.heartbeats?.mail_poll)" />
        <div>
          <small>邮件轮询</small>
          <strong>{{ heartbeatLabel(summary.heartbeats?.mail_poll) }}</strong>
        </div>
        <time>{{ formatTime(summary.heartbeats?.mail_poll?.updated_at) }}</time>
      </div>
      <div class="health-item">
        <span class="status-dot" :class="heartbeatClass(summary.heartbeats?.monitor)" />
        <div>
          <small>监控任务</small>
          <strong>{{ heartbeatLabel(summary.heartbeats?.monitor) }}</strong>
        </div>
        <time>{{ formatTime(summary.heartbeats?.monitor?.updated_at) }}</time>
      </div>
      <div class="health-item">
        <span class="status-dot" :class="channelState.color" />
        <div>
          <small>钉钉通道</small>
          <strong>{{ channelState.label }}</strong>
        </div>
        <time>{{ formatTime(summary.dingtalk?.channel?.updated_at) }}</time>
      </div>
      <div class="health-item alert-total">
        <span class="status-dot" :class="summary.alerts?.open ? 'danger' : 'success'" />
        <div>
          <small>当前告警</small>
          <strong>{{ summary.alerts?.open || 0 }} 项</strong>
        </div>
        <time>
          严重 {{ summary.alerts?.critical || 0 }} / 警告 {{ summary.alerts?.warning || 0 }}
        </time>
      </div>
    </section>

    <div class="view-switch" role="tablist" aria-label="告警视图">
      <button :class="{ active: view === 'current' }" type="button" @click="changeView('current')">
        当前告警
        <strong>{{ currentCount }}</strong>
      </button>
      <button
        :class="{ active: view === 'resolved' }"
        type="button"
        @click="changeView('resolved')"
      >
        恢复历史
        <strong>{{ summary.alerts?.resolved || 0 }}</strong>
      </button>
    </div>

    <section class="alerts-panel" aria-label="运行告警列表">
      <div class="table-scroll">
        <el-table
          v-loading="loading"
          :data="alerts"
          row-key="id"
          class="alerts-table"
          empty-text="当前视图没有告警"
          @row-click="openDetail"
        >
          <el-table-column label="级别" width="90">
            <template #default="{ row }">
              <el-tag :type="row.severity === 'critical' ? 'danger' : 'warning'" effect="light">
                {{ row.severity === 'critical' ? '严重' : '警告' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="告警" min-width="230">
            <template #default="{ row }">
              <div class="alert-title">
                <strong>{{ row.title }}</strong>
                <span>{{ row.summary }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="当前值 / 阈值" min-width="220">
            <template #default="{ row }">
              <code>{{ compact(row.current_value) }}</code>
              <small class="threshold">阈值：{{ compact(row.threshold) }}</small>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="104">
            <template #default="{ row }">
              <el-tag :type="statusType(row.status)">{{ statusLabel(row.status) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="持续时间" width="106">
            <template #default="{ row }">
              {{ duration(row.first_triggered_at, row.resolved_at) }}
            </template>
          </el-table-column>
          <el-table-column label="最近通知" width="152">
            <template #default="{ row }">{{ formatTime(row.last_notified_at) }}</template>
          </el-table-column>
          <el-table-column v-if="view === 'current'" label="操作" width="96">
            <template #default="{ row }">
              <el-button
                v-if="row.status === 'open'"
                link
                type="primary"
                @click.stop="requestAcknowledge(row)"
              >
                确认
              </el-button>
              <span v-else class="muted">已确认</span>
            </template>
          </el-table-column>
        </el-table>
      </div>
      <footer class="pagination-row">
        <el-pagination
          v-model:current-page="page"
          :page-size="pageSize"
          :total="total"
          layout="total, prev, pager, next"
          @current-change="loadAlerts"
        />
      </footer>
    </section>

    <el-drawer v-model="drawerVisible" title="告警详情" size="min(680px, 100%)" destroy-on-close>
      <div v-loading="detailLoading" class="detail-content">
        <template v-if="detail">
          <section class="detail-section">
            <div class="detail-heading">
              <h2>{{ detail.alert.title }}</h2>
              <el-tag :type="statusType(detail.alert.status)">
                {{ statusLabel(detail.alert.status) }}
              </el-tag>
            </div>
            <p>{{ detail.alert.summary }}</p>
            <dl class="detail-grid">
              <div>
                <dt>规则</dt>
                <dd>{{ detail.alert.rule_key }}</dd>
              </div>
              <div>
                <dt>首次触发</dt>
                <dd>{{ formatTime(detail.alert.first_triggered_at) }}</dd>
              </div>
              <div>
                <dt>当前值</dt>
                <dd>{{ compact(detail.alert.current_value) }}</dd>
              </div>
              <div>
                <dt>触发阈值</dt>
                <dd>{{ compact(detail.alert.threshold) }}</dd>
              </div>
              <div v-if="detail.alert.acknowledged_by">
                <dt>确认人</dt>
                <dd>{{ detail.alert.acknowledged_by }}</dd>
              </div>
              <div v-if="detail.alert.acknowledgment_reason" class="wide">
                <dt>确认原因</dt>
                <dd>{{ detail.alert.acknowledgment_reason }}</dd>
              </div>
            </dl>
            <el-button
              v-if="detail.alert.status === 'open'"
              type="primary"
              @click="requestAcknowledge(detail.alert)"
            >
              确认告警
            </el-button>
            <el-button
              v-if="
                detail.alert.rule_key.startsWith('smtp.') ||
                detail.alert.rule_key.startsWith('mail_jobs.')
              "
              @click="$router.push('/operations')"
            >
              前往异常处理
            </el-button>
          </section>
          <section class="detail-section">
            <h2>通知记录</h2>
            <el-timeline v-if="detail.notifications.length">
              <el-timeline-item
                v-for="item in detail.notifications"
                :key="item.id"
                :timestamp="formatTime(item.updated_at)"
              >
                <strong>{{ kindLabel(item.kind) }}</strong>
                <span class="timeline-status">{{ notificationLabel(item.status) }}</span>
                <p v-if="item.error_summary">{{ item.error_summary }}</p>
              </el-timeline-item>
            </el-timeline>
            <el-empty v-else description="暂无通知记录" :image-size="72" />
          </section>
        </template>
      </div>
    </el-drawer>

    <el-dialog
      v-model="ackVisible"
      title="确认告警"
      width="min(480px, calc(100% - 28px))"
      :close-on-click-modal="!acknowledging"
    >
      <label class="reason-label" for="ack-reason">确认原因</label>
      <el-input
        id="ack-reason"
        v-model="ackReason"
        type="textarea"
        :rows="4"
        maxlength="500"
        show-word-limit
        placeholder="请填写核查进展或处置依据（至少 3 个字符）"
      />
      <template #footer>
        <el-button :disabled="acknowledging" @click="ackVisible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="acknowledging"
          :disabled="ackReason.trim().length < 3"
          @click="acknowledge"
        >
          确认
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Bell, Refresh, VideoPlay } from '@element-plus/icons-vue'
import { monitoringApi } from '@/api/monitoring'

// 汇总告警状态、定时任务心跳和钉钉通道信息。
const summary = ref({ alerts: {}, heartbeats: {}, dingtalk: null })
// 当前页告警列表，total 为所选视图下全部匹配的告警数。
const alerts = ref([])
const total = ref(0)
// 页码从 1 开始，每次读取 pageSize 条告警。
const page = ref(1)
const pageSize = 20
// current 包含未确认和已确认的告警，历史视图只显示已恢复记录。
const view = ref('current')
// 分别标记读取数据、手动执行检查和发送测试通知的进度。
const loading = ref(false)
const running = ref(false)
const testing = ref(false)
// 汇总或列表读取失败时保留错误提示，并停用测试入口。
const loadError = ref('')
// 详情抽屉的打开状态、加载进度和当前告警的完整信息。
const drawerVisible = ref(false)
const detailLoading = ref(false)
const detail = ref(null)
// 确认弹窗独立保留所选告警和确认原因，提交期间显示处理中。
const ackVisible = ref(false)
const ackReason = ref('')
const selectedAlert = ref(null)
const acknowledging = ref(false)

// 确认表示已有人员跟进。告警恢复前仍计入当前数量，与列表的筛选范围一致。
const currentCount = computed(
  () => (summary.value.alerts?.open || 0) + (summary.value.alerts?.acknowledged || 0)
)
// 监控未停用且钉钉配置齐全时，通道才可用于测试。
const channelConfigured = computed(
  () => summary.value.enabled !== false && summary.value.dingtalk?.configured === true
)
// 刷新或运行检查期间禁止测试，避免使用过期的通道状态。
const canTest = computed(
  () => channelConfigured.value && !loading.value && !running.value && !loadError.value
)
// 通道配置和投递回执分别展示。仅有配置不能证明群里已收到通知。
const channelState = computed(() => {
  if (!summary.value.dingtalk) return { label: '暂无记录', color: 'neutral' }
  if (summary.value.enabled === false) return { label: '已停用', color: 'neutral' }
  if (!channelConfigured.value) return { label: '未配置', color: 'warning' }
  const status = summary.value.dingtalk.channel?.status
  if (status === 'sent') return { label: '上次发送成功', color: 'success' }
  if (status === 'failed') return { label: '上次发送异常', color: 'danger' }
  if (['pending', 'sending', 'dispatching'].includes(status)) {
    return { label: notificationLabel(status), color: 'running' }
  }
  return { label: '已配置，待验证', color: 'warning' }
})
// 按最近一次心跳结果展示任务状态。
const heartbeatLabel = (item) =>
  ({ success: '正常', failure: '失败', running: '运行中' })[item?.last_status] || '暂无记录'
// 为任务状态选取样式，缺少心跳时使用中性色。
const heartbeatClass = (item) =>
  ({ success: 'success', failure: 'danger', running: 'running' })[item?.last_status] || 'neutral'
// 区分尚未确认、人工已确认和故障已恢复三个阶段。
const statusLabel = (status) =>
  ({ open: '未确认', acknowledged: '已确认', resolved: '已恢复' })[status] || status
// 根据告警处理阶段选择列表标签颜色。
const statusType = (status) =>
  ({ open: 'danger', acknowledged: 'warning', resolved: 'success' })[status] || 'info'
// 按通知用途区分首次触发、提醒、恢复和测试记录。
const kindLabel = (kind) =>
  ({ triggered: '首次通知', reminder: '重复提醒', recovered: '恢复通知', test: '测试通知' })[
    kind
  ] || kind
// 显示单次通知的投递进度，保留未识别的状态码。
const notificationLabel = (status) =>
  ({
    pending: '待发送',
    sending: '发送中',
    dispatching: '提交中',
    sent: '已发送',
    failed: '发送失败',
    suppressed: '已停止补发'
  })[status] || status
// 将规则阈值和实测值压缩为单行 JSON，供详情页对照。
const compact = (value) => JSON.stringify(value || {})
// 兼容数据库用空格分隔的本地日期时间。
const parseTime = (value) => new Date(String(value || '').replace(' ', 'T'))
// 用本地时间显示到分钟，解析失败时保留原始值。
const formatTime = (value) => {
  if (!value) return '—'
  const parsed = parseTime(value)
  return Number.isNaN(parsed.getTime())
    ? value
    : parsed.toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit'
      })
}
// 计算告警持续时间，尚未恢复时计至当前，最小单位为分钟。
const duration = (start, end) => {
  const from = parseTime(start)
  const to = end ? parseTime(end) : new Date()
  if (Number.isNaN(from.getTime()) || Number.isNaN(to.getTime())) return '—'
  const minutes = Math.max(0, Math.floor((to - from) / 60000))
  if (minutes < 60) return `${minutes} 分钟`
  if (minutes < 1440) return `${Math.floor(minutes / 60)} 小时`
  return `${Math.floor(minutes / 1440)} 天`
}

// 读取最新监控概况和通知通道状态。
const loadSummary = async () => {
  summary.value = await monitoringApi.summary()
}
// 按当前或已恢复视图请求对应的告警分页。
const loadAlerts = async () => {
  const data = await monitoringApi.alerts({
    status: view.value === 'current' ? 'open,acknowledged' : 'resolved',
    page: page.value,
    page_size: pageSize
  })
  alerts.value = data.alerts || []
  total.value = data.total || 0
}
// 并行刷新概况和告警列表，只读取现有结果。
const refreshAll = async () => {
  loading.value = true
  loadError.value = ''
  try {
    await Promise.all([loadSummary(), loadAlerts()])
  } catch (error) {
    loadError.value = error.response?.data?.error || '运行监控数据加载失败'
  } finally {
    loading.value = false
  }
}
// 切换告警视图并从第一页重新查询。
const changeView = (value) => {
  view.value = value
  page.value = 1
  loadAlerts()
}
// 打开详情抽屉并按选中告警的编号读取记录。
const openDetail = async (row) => {
  drawerVisible.value = true
  detailLoading.value = true
  // 先清空上一条告警的详情，防止新请求等待或失败时展示旧记录。
  detail.value = null
  try {
    detail.value = await monitoringApi.detail(row.id)
  } finally {
    detailLoading.value = false
  }
}
// 保存待确认的告警，清空上一次输入的确认原因。
const requestAcknowledge = (row) => {
  selectedAlert.value = row
  ackReason.value = ''
  ackVisible.value = true
}
// 提交人工跟进说明，成功后同步列表、概况和侧栏计数。
const acknowledge = async () => {
  if (ackReason.value.trim().length < 3) return
  acknowledging.value = true
  try {
    await monitoringApi.acknowledge(selectedAlert.value.id, ackReason.value.trim())
    ElMessage.success('告警已确认')
    ackVisible.value = false
    drawerVisible.value = false
    await refreshAll()
    // 通知工作台布局重新获取侧栏计数，无需等待下一次定时刷新。
    window.dispatchEvent(new CustomEvent('operations-updated'))
  } finally {
    acknowledging.value = false
  }
}
// 立即执行一次监控检查，完成后重新读取检查结果。
const runNow = async () => {
  running.value = true
  try {
    await monitoringApi.run()
    ElMessage.success('运行检查已完成')
    await refreshAll()
  } finally {
    running.value = false
  }
}
// 用户确认后向实际钉钉群发送测试通知，随后刷新通道状态。
const sendTest = async () => {
  if (!canTest.value || testing.value) return
  testing.value = true
  try {
    const confirmed = await ElMessageBox.confirm(
      '将向已配置的钉钉群发送一条测试通知，群成员可见。是否继续？',
      '确认发送测试通知',
      { type: 'warning', confirmButtonText: '确认发送', cancelButtonText: '取消' }
    ).catch(() => false)
    if (!confirmed || !canTest.value) return
    try {
      await monitoringApi.testNotification()
      ElMessage.success('钉钉已接受测试通知，请在群内核对')
    } finally {
      await loadSummary()
    }
  } finally {
    testing.value = false
  }
}

onMounted(refreshAll)
</script>

<style scoped>
.monitoring-page {
  max-width: 1600px;
}
.page-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 20px;
  margin-bottom: 20px;
}
.eyebrow {
  display: block;
  margin-bottom: 6px;
  color: #176b55;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.14em;
}
.page-header h1 {
  margin: 0;
  color: #182230;
  font-size: 28px;
  line-height: 1.25;
}
.header-actions {
  display: flex;
  gap: 8px;
}
.channel-alert {
  margin-bottom: 14px;
}
.health-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(190px, 1fr));
  margin-bottom: 18px;
  border: 1px solid #dfe5ed;
  border-radius: 8px;
  background: #fff;
}
.health-item {
  display: grid;
  grid-template-columns: 10px 1fr;
  gap: 5px 10px;
  align-items: center;
  min-width: 0;
  padding: 16px;
  border-right: 1px solid #e7ebf1;
}
.health-item:last-child {
  border-right: 0;
}
.health-item div {
  min-width: 0;
}
.health-item small,
.health-item strong {
  display: block;
}
.health-item small {
  color: #78869a;
  font-size: 12px;
}
.health-item strong {
  margin-top: 3px;
  color: #223248;
}
.health-item time {
  grid-column: 2;
  color: #8a97a8;
  font-size: 11px;
  overflow-wrap: anywhere;
}
.status-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: #a6b0bd;
}
.status-dot.success {
  background: #238569;
}
.status-dot.warning {
  background: #c8891c;
}
.status-dot.danger {
  background: #c74757;
}
.status-dot.running {
  background: #2774c9;
}
.view-switch {
  display: inline-flex;
  gap: 2px;
  padding: 3px;
  margin-bottom: 14px;
  border: 1px solid #dfe5ed;
  border-radius: 8px;
  background: #eef2f7;
}
.view-switch button {
  min-width: 132px;
  height: 38px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: #59687c;
  cursor: pointer;
}
.view-switch button.active {
  background: #fff;
  color: #176b55;
  box-shadow: 0 1px 4px rgba(25, 38, 58, 0.12);
}
.view-switch strong {
  margin-left: 8px;
}
.alerts-panel {
  overflow: hidden;
  border: 1px solid #dfe5ed;
  border-radius: 8px;
  background: #fff;
}
.table-scroll {
  width: 100%;
  overflow-x: auto;
}
.alerts-table {
  min-width: 1050px;
  cursor: pointer;
}
.alert-title strong,
.alert-title span {
  display: block;
}
.alert-title span {
  margin-top: 4px;
  color: #718096;
  font-size: 12px;
}
code {
  display: block;
  color: #334155;
  white-space: normal;
  overflow-wrap: anywhere;
}
.threshold {
  display: block;
  margin-top: 4px;
  color: #7b899c;
  overflow-wrap: anywhere;
}
.muted {
  color: #8a98aa;
}
.pagination-row {
  display: flex;
  justify-content: flex-end;
  padding: 14px 16px;
  border-top: 1px solid #e7ebf1;
}
.detail-content {
  min-height: 220px;
}
.detail-section {
  padding-bottom: 22px;
  margin-bottom: 22px;
  border-bottom: 1px solid #e7ebf1;
}
.detail-section:last-child {
  border-bottom: 0;
}
.detail-heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}
.detail-heading h2,
.detail-section h2 {
  margin: 0 0 14px;
  color: #26364a;
  font-size: 17px;
}
.detail-section p {
  color: #59687c;
}
.detail-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px 20px;
  margin: 18px 0;
}
.detail-grid .wide {
  grid-column: 1 / -1;
}
.detail-grid dt {
  margin-bottom: 4px;
  color: #7b899c;
  font-size: 12px;
}
.detail-grid dd {
  margin: 0;
  color: #253348;
  overflow-wrap: anywhere;
}
.timeline-status {
  margin-left: 8px;
  color: #66758a;
}
.reason-label {
  display: block;
  margin-bottom: 8px;
  color: #344257;
  font-weight: 650;
}
@media (max-width: 900px) {
  .health-strip {
    grid-template-columns: 1fr 1fr;
  }
  .health-item:nth-child(2) {
    border-right: 0;
  }
  .health-item:nth-child(-n + 2) {
    border-bottom: 1px solid #e7ebf1;
  }
}
@media (max-width: 760px) {
  .page-header {
    align-items: flex-start;
    flex-direction: column;
  }
  .page-header h1 {
    font-size: 24px;
  }
  .header-actions {
    width: 100%;
    overflow-x: auto;
  }
  .health-strip {
    grid-template-columns: 1fr;
  }
  .health-item {
    border-right: 0;
    border-bottom: 1px solid #e7ebf1;
  }
  .health-item:last-child {
    border-bottom: 0;
  }
  .view-switch {
    width: 100%;
  }
  .view-switch button {
    flex: 1;
    min-width: 0;
  }
  .pagination-row {
    justify-content: center;
    overflow-x: auto;
  }
  .detail-grid {
    grid-template-columns: 1fr;
  }
  .detail-grid .wide {
    grid-column: auto;
  }
}
</style>
