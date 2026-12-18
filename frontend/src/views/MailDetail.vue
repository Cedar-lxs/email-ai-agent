<template>
  <div class="mail-detail-container" v-loading="loading">
    <div class="page-header">
      <el-button @click="goBack" text>
        <el-icon><ArrowLeft /></el-icon>
        返回列表
      </el-button>
      <router-link
        v-if="mail && mailStatus === 'escalated'"
        :to="{ name: 'Tickets', query: { ticket: mail.message_id } }"
        class="ticket-link"
      >
        查看人工工单
      </router-link>
    </div>

    <div v-if="mail" class="detail-content">
      <el-card class="info-card">
        <div class="mail-header">
          <div>
            <h1>{{ mail.subject || '（无主题）' }}</h1>
            <p class="mail-meta">
              <span>发件人: {{ mail.sender }}</span>
              <span style="margin: 0 12px">|</span>
              <span>{{ formatMailTime(mail.received_at, true) }}</span>
            </p>
            <p v-if="replyTo" class="mail-meta">指定回复地址　{{ replyTo }}</p>
            <p v-if="recipient && mailStatus === 'draft_ready'" class="mail-meta">
              {{ addressWarning ? '原件发件地址' : '最终收件人' }}　
              <strong>{{ recipient }}</strong>
            </p>
          </div>
          <el-tag :type="getStatusType(mailStatus)" size="large">
            {{ getStatusLabel(mailStatus) }}
            <span v-if="mail.intent">· {{ mail.intent }}</span>
          </el-tag>
        </div>
      </el-card>

      <el-alert
        v-if="mailStatus === 'escalated' && mail.notes"
        :title="mail.notes"
        type="info"
        :closable="false"
        show-icon
      />
      <el-alert
        v-if="addressWarning && mailStatus !== 'replied'"
        type="warning"
        show-icon
        :closable="false"
        title="收件地址需人工核实，已暂停工作台发送"
        :description="addressWarning"
      />
      <el-alert
        v-if="sending || stale"
        type="warning"
        show-icon
        :closable="false"
        :title="sending ? '投递已登记，暂不可修改或撤销' : '请重新核对最新邮件状态'"
      >
        <span v-if="stale">请先复制需要保留的内容，刷新会重新加载服务器上的正文。</span>
        <el-button link type="primary" @click="loadDetail">刷新邮件</el-button>
      </el-alert>

      <el-alert
        v-if="mailStatus === 'awaiting_confirmation'"
        type="warning"
        show-icon
        :closable="false"
        title="邮件可能已经发出，请先核实发送结果"
      >
        请核对邮箱的已发送记录，再前往
        <router-link to="/operations">异常处理中心</router-link>
        确认结果。核实前请勿重复发送。
      </el-alert>

      <!-- 并排对比视图 -->
      <el-row :gutter="20" class="comparison-row">
        <el-col :xs="24" :lg="12">
          <el-card class="comparison-card">
            <template #header>
              <div class="card-header">
                <span class="section-index">01</span>
                <h3>客户原始邮件</h3>
                <el-link
                  v-if="originalAvailable"
                  :href="mailApi.originalUrl(mail.message_id)"
                  type="primary"
                >
                  下载原始邮件
                </el-link>
                <small v-else>原文只读</small>
              </div>
            </template>
            <div class="mail-body readonly">{{ mail.original_body || '（无正文）' }}</div>
          </el-card>
        </el-col>

        <el-col :xs="24" :lg="12">
          <el-card class="comparison-card">
            <template #header>
              <div class="card-header">
                <span class="section-index">02</span>
                <h3>{{ replyHeading }}</h3>
                <small>{{ replySubject }}</small>
              </div>
            </template>

            <el-input
              v-if="mailStatus === 'draft_ready'"
              v-model="draftBody"
              :readonly="busy"
              type="textarea"
              :rows="20"
              placeholder="编辑回复内容..."
              class="draft-editor"
            />
            <div v-else class="mail-body readonly">{{ draftBody || '（无回复内容）' }}</div>

            <div v-if="mailStatus === 'draft_ready'" class="editor-actions">
              <el-button @click="handleSave" :loading="saving" :disabled="busy">
                <el-icon><DocumentChecked /></el-icon>
                保存修改
              </el-button>
            </div>
          </el-card>
        </el-col>
      </el-row>

      <el-card class="decision-card">
        <template #header>
          <div class="card-header">
            <span class="section-index">03</span>
            <h3>处理决策</h3>
            <small>处理过程摘要</small>
          </div>
        </template>
        <el-descriptions :column="2" border size="small" class="decision-details">
          <el-descriptions-item label="最终动作">
            <el-tag :type="getStatusType(summary.action)" size="small">
              {{ getStatusLabel(summary.action) }}
            </el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="本地知识">
            {{ Number(decision.local_knowledge_hits || 0) }} 条
          </el-descriptions-item>
          <el-descriptions-item label="博查检索">
            {{ decision.used_web_search ? '已使用' : '未使用' }}
          </el-descriptions-item>
          <el-descriptions-item label="媒体 / 附件">
            {{ Number(decision.media_count ?? media.length) }} /
            {{ Number(decision.attachment_count ?? attachments.length) }}
          </el-descriptions-item>
          <el-descriptions-item label="阻断原因" :span="2">
            <div class="tag-list">
              <el-tag v-for="reason in summary.reasons" :key="reason" type="warning" size="small">
                {{ reason }}
              </el-tag>
              <span v-if="!summary.reasons.length" class="muted">无</span>
            </div>
          </el-descriptions-item>
          <el-descriptions-item label="信号" :span="2">
            <div class="tag-list">
              <el-tag
                v-for="signal in decision.signals || []"
                :key="signal"
                type="info"
                size="small"
              >
                {{ signal }}
              </el-tag>
              <span v-if="!(decision.signals || []).length" class="muted">无</span>
            </div>
          </el-descriptions-item>
        </el-descriptions>
      </el-card>

      <el-card v-if="attachments.length" class="attachments-card">
        <template #header>
          <div class="card-header">
            <span class="section-index">04</span>
            <h3>普通附件</h3>
            <small>{{ attachments.length }} 个文件</small>
          </div>
        </template>
        <div class="attachment-list">
          <div v-for="item in attachments" :key="item.attachment_id" class="attachment-item">
            <div class="attachment-main">
              <strong>{{ item.filename }}</strong>
              <small>
                {{ item.content_type || '未知类型' }} · {{ formatSize(item.size_bytes) }}
              </small>
            </div>
            <el-tag size="small" :type="attachmentStatusType(item.extraction_status)">
              {{ attachmentStatusLabel(item.extraction_status) }}
            </el-tag>
            <el-link :href="attachmentDownloadUrl(item)" target="_blank" type="primary">
              下载
            </el-link>
            <p class="attachment-preview">{{ item.extracted_text || '未提取文本内容' }}</p>
          </div>
        </div>
      </el-card>

      <!-- 知识依据和操作 -->
      <el-card v-if="hasMultimodalData" class="multimodal-card">
        <template #header>
          <div class="card-header">
            <span class="section-index">03</span>
            <h3>图片与视频识别</h3>
            <small>
              {{
                multimodal.confidence !== undefined
                  ? `置信度 ${Math.round((multimodal.confidence || 0) * 100)}%`
                  : '待审核参考'
              }}
            </small>
          </div>
        </template>

        <el-alert
          v-if="multimodal.risk_signals && multimodal.risk_signals.length"
          title="识别到风险信号，建议人工复核"
          type="warning"
          :closable="false"
          style="margin-bottom: 16px"
        />

        <el-alert
          v-if="multimodal.errors && multimodal.errors.length"
          :title="multimodal.errors.join('；')"
          type="info"
          :closable="false"
          style="margin-bottom: 16px"
        />

        <div class="multimodal-grid">
          <div class="visual-summary">
            <p class="visual-summary-text">{{ multimodal.summary || '暂无识别摘要' }}</p>
            <div class="signal-groups">
              <div v-for="group in visualGroups" :key="group.label" class="signal-group">
                <span>{{ group.label }}</span>
                <div>
                  <el-tag v-for="item in group.items" :key="item" :type="group.type" size="small">
                    {{ item }}
                  </el-tag>
                  <small v-if="!group.items.length">暂无</small>
                </div>
              </div>
            </div>
          </div>

          <div v-if="media.length" class="media-list">
            <div v-for="item in media" :key="item.media_id" class="media-item">
              <img
                v-if="isPreviewImage(item)"
                :src="mediaPreviewUrl(item)"
                :alt="item.filename"
                class="media-preview"
              />
              <div v-else class="media-file">
                <el-icon><VideoCamera /></el-icon>
              </div>
              <div class="media-meta">
                <strong>{{ item.filename }}</strong>
                <small>{{ mediaLabel(item) }} · {{ formatSize(item.size_bytes) }}</small>
              </div>
            </div>
          </div>
        </div>
      </el-card>

      <el-row :gutter="20" class="action-row">
        <el-col :xs="24" :lg="16">
          <el-card class="evidence-card">
            <template #header>
              <div class="card-header">
                <span class="section-index">{{ hasMultimodalData ? '04' : '03' }}</span>
                <h3>知识依据</h3>
                <small>
                  {{
                    retrieval.mode === 'web_search_fallback'
                      ? '本地知识不足时采用的外部通用参考'
                      : '本地知识置信度阈值 ≥ 65%'
                  }}
                </small>
              </div>
            </template>

            <el-alert
              v-if="retrieval.degraded_reason"
              :title="retrieval.degraded_reason"
              type="warning"
              :closable="false"
              style="margin-bottom: 16px"
            />

            <div v-if="retrieval.hits && retrieval.hits.length > 0" class="evidence-list">
              <div v-for="(hit, index) in retrieval.hits" :key="index" class="evidence-item">
                <div class="evidence-header">
                  <div>
                    <strong>{{ hit.section || hit.source }}</strong>
                    <a
                      v-if="hit.external"
                      class="evidence-link"
                      :href="hit.source"
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      {{ hit.source }}
                    </a>
                    <small v-else>{{ hit.source }}</small>
                  </div>
                  <el-tag :type="hit.external ? 'warning' : 'success'">
                    {{ hit.external ? '外部通用参考' : `${Math.round((hit.score || 0) * 100)}%` }}
                  </el-tag>
                </div>
                <el-progress
                  v-if="!hit.external"
                  :percentage="Math.round((hit.score || 0) * 100)"
                  :show-text="false"
                  :stroke-width="6"
                />
              </div>
            </div>

            <el-empty v-else description="暂无合格知识依据" />
          </el-card>
        </el-col>

        <el-col :xs="24" :lg="8" v-if="mailStatus === 'draft_ready'">
          <el-card class="action-card">
            <template #header>
              <div class="card-header">
                <span class="section-index">{{ hasMultimodalData ? '05' : '04' }}</span>
                <h3>审核操作</h3>
              </div>
            </template>

            <el-space direction="vertical" :size="12" style="width: 100%">
              <el-button
                type="primary"
                size="large"
                :loading="approving"
                :disabled="!canApprove"
                @click="handleApprove"
                style="width: 100%"
              >
                <el-icon><Select /></el-icon>
                确认并发送
              </el-button>

              <el-divider />

              <el-input
                v-model="rejectReason"
                placeholder="填写拒绝原因"
                type="textarea"
                :rows="3"
              />

              <el-button
                type="danger"
                :loading="rejecting"
                :disabled="busy || !rejectReason.trim()"
                @click="handleReject"
                style="width: 100%"
              >
                <el-icon><Close /></el-icon>
                拒绝
              </el-button>

              <el-divider />

              <el-popconfirm title="确认永久删除此邮件及草稿？" @confirm="handleDelete">
                <template #reference>
                  <el-button type="danger" text style="width: 100%" :disabled="busy">
                    <el-icon><Delete /></el-icon>
                    删除邮件
                  </el-button>
                </template>
              </el-popconfirm>
            </el-space>
          </el-card>
        </el-col>
      </el-row>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  ArrowLeft,
  DocumentChecked,
  Select,
  Close,
  Delete,
  VideoCamera
} from '@element-plus/icons-vue'
import { mailApi } from '@/api/mail'
import {
  getDecisionSummary,
  getStatusLabel,
  getStatusType,
  formatMailTime
} from '@/utils/mailDisplay'

const router = useRouter()
const route = useRoute()

const loading = ref(false)
const saving = ref(false)
const approving = ref(false)
const rejecting = ref(false)
const deleting = ref(false)
const stale = ref(false)
const draftVersion = ref(null)
const recipient = ref('')
const replyTo = ref('')
const addressWarning = ref('')
const originalAvailable = ref(false)
const busy = computed(
  () =>
    loading.value ||
    saving.value ||
    approving.value ||
    rejecting.value ||
    deleting.value ||
    stale.value
)
const canApprove = computed(
  () => !busy.value && !addressWarning.value && !!recipient.value && !!draftVersion.value
)

const mail = ref(null)
const draftBody = ref('')
const rejectReason = ref('')
const retrieval = ref({})
const media = ref([])
const multimodal = ref({})
const decision = ref({})
const deliveryStatus = ref('')
const mailStatus = computed(() => deliveryStatus.value || mail.value?.status)
const sending = computed(() => ['prepared', 'sending'].includes(mailStatus.value))
const replyHeading = computed(() => {
  if (mailStatus.value === 'replied') return '已发送正文'
  if (sending.value || mailStatus.value === 'awaiting_confirmation') return '投递正文'
  return '回复草稿'
})
const summary = computed(() => getDecisionSummary(decision.value, mailStatus.value))
const attachments = ref([])

const replySubject = computed(() => {
  if (!mail.value) return ''
  const subject = mail.value.subject || ''
  return subject.startsWith('Re:') ? subject : `Re: ${subject}`
})

const hasMultimodalData = computed(() => {
  return media.value.length > 0 || Object.keys(multimodal.value || {}).length > 0
})

const visualGroups = computed(() => {
  const data = multimodal.value || {}
  return [
    {
      label: '交换机类型',
      items: [switchTypeLabel(data.switch_management_type)].filter(Boolean),
      type: switchTypeTag(data.switch_management_type)
    },
    {
      label: '型号',
      items: [...(data.model_numbers || []), ...(data.product_identifiers || [])],
      type: 'success'
    },
    { label: '设备 ID', items: data.device_ids || [], type: 'info' },
    { label: '端口组成', items: data.port_composition || [], type: 'info' },
    { label: 'Ver', items: data.versions || [], type: 'info' },
    { label: '标签文字', items: data.label_text || data.visible_text || [], type: '' },
    { label: '故障信号', items: data.fault_signals || [], type: 'warning' },
    { label: '连接状态', items: data.connection_state || [], type: 'info' },
    { label: '指示灯', items: data.indicator_state || [], type: 'info' },
    { label: '风险信号', items: data.risk_signals || [], type: 'danger' },
    { label: '需补充', items: data.needed_information || [], type: '' }
  ]
})

const switchTypeLabel = (type) => {
  if (type === 'managed') return '管理型交换机'
  if (type === 'unmanaged') return '非管理型交换机'
  return ''
}

const switchTypeTag = (type) => {
  if (type === 'managed') return 'primary'
  if (type === 'unmanaged') return 'success'
  return ''
}

const loadDetail = async () => {
  loading.value = true
  try {
    const messageId = String(route.params.id || '')
    if (!messageId) {
      ElMessage.error('邮件标识无效')
      router.replace('/mails')
      return
    }
    const data = await mailApi.getDetail(messageId)
    mail.value = data.mail
    // 草稿使用独立的编辑状态，审核时可随时对照未改动的客户原文。
    draftBody.value = data.draft_body || ''
    draftVersion.value = data.draft_version
    recipient.value = data.resolved_recipient || ''
    replyTo.value = data.reply_to || ''
    addressWarning.value = data.address_warning || ''
    originalAvailable.value = !!data.original_available
    stale.value = false
    retrieval.value = data.retrieval || {}
    media.value = data.media || []
    multimodal.value = data.multimodal || {}
    decision.value = data.decision || {}
    deliveryStatus.value = data.delivery_status || ''
    attachments.value = data.attachments || []
  } catch (error) {
    console.error('加载邮件详情失败:', error)
    if (error?.response?.status === 404) router.replace('/mails')
  } finally {
    loading.value = false
  }
}

const handleConflict = async (error) => {
  if (error?.response?.data?.status === 'awaiting_confirmation') {
    deliveryStatus.value = 'awaiting_confirmation'
    await loadDetail()
  } else if (error?.response?.status === 409 || !error?.response || error.response.status >= 500) {
    // 不覆盖未保存的本地修改，也不允许持有旧版本的页面再次发信。
    stale.value = true
  }
}

const handleSave = async () => {
  if (busy.value) return
  saving.value = true
  try {
    const result = await mailApi.saveDraft(
      mail.value.message_id,
      draftBody.value,
      draftVersion.value
    )
    draftBody.value = result.draft_body
    draftVersion.value = result.draft_version
    ElMessage.success('草稿已保存')
  } catch (error) {
    await handleConflict(error)
  } finally {
    saving.value = false
  }
}

const handleApprove = async () => {
  if (!canApprove.value) return
  if (!draftBody.value.trim()) {
    ElMessage.warning('回复内容不能为空')
    return
  }

  approving.value = true
  try {
    await ElMessageBox.confirm(`确认发送给 ${recipient.value}？`, '确认操作', {
      confirmButtonText: '确认发送',
      cancelButtonText: '取消',
      type: 'warning'
    })

    // 审批时一并提交编辑框的最新正文，用户无需先单独保存草稿。
    await mailApi.approve(mail.value.message_id, draftBody.value, draftVersion.value)
    ElMessage.success('邮件已成功发送')
    router.push('/mails')
  } catch (error) {
    if (error !== 'cancel' && error !== 'close') await handleConflict(error)
  } finally {
    approving.value = false
  }
}

const handleReject = async () => {
  if (busy.value) return
  if (!rejectReason.value.trim()) {
    ElMessage.warning('请填写拒绝原因')
    return
  }

  rejecting.value = true
  try {
    await mailApi.reject(mail.value.message_id, rejectReason.value, draftVersion.value)
    ElMessage.success('草稿已拒绝')
    router.push('/mails')
  } catch (error) {
    await handleConflict(error)
  } finally {
    rejecting.value = false
  }
}

const handleDelete = async () => {
  if (busy.value) return
  deleting.value = true
  try {
    await mailApi.delete([mail.value.message_id], draftVersion.value)
    ElMessage.success('已删除')
    router.push('/mails')
  } catch (error) {
    await handleConflict(error)
  } finally {
    deleting.value = false
  }
}

const goBack = () => {
  router.back()
}

const isPreviewImage = (item) => {
  return String(item.content_type || '').startsWith('image/')
}

const mediaPreviewUrl = (item) => {
  return mailApi.mediaUrl(mail.value?.message_id, item.media_id)
}

const attachmentDownloadUrl = (item) => {
  return mailApi.attachmentUrl(mail.value?.message_id, item.attachment_id)
}

// 视频关键帧本身是图片，先按来源识别，避免把它标为普通图片附件。
const mediaLabel = (item) => {
  if (item.source === 'video_frame') return '视频关键帧'
  if (item.source === 'inline_cid') return '正文内嵌图片'
  if (item.source === 'inline_data') return 'HTML 内嵌图片'
  if (String(item.content_type || '').startsWith('video/')) return '视频附件'
  return '图片附件'
}

const formatSize = (size) => {
  const value = Number(size || 0)
  if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KB`
  return `${value} B`
}

const attachmentStatusLabel = (status) =>
  ({
    extracted: '已提取',
    metadata_only: '仅元数据',
    extraction_failed: '提取失败',
    not_extracted: '未提取'
  })[status] || '未提取'

const attachmentStatusType = (status) =>
  ({
    extracted: 'success',
    extraction_failed: 'danger',
    metadata_only: 'info'
  })[status] || 'warning'

onMounted(() => {
  loadDetail()
})
</script>

<style scoped>
.mail-detail-container {
  max-width: 1600px;
}

.page-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 20px;
}

.ticket-link {
  font-size: 14px;
  color: #1f5bc4;
  text-underline-offset: 3px;
}

.info-card,
.detail-content > .el-alert {
  margin-bottom: 20px;
}

.mail-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 20px;
}

.mail-header h1 {
  margin: 0 0 8px;
  font-size: 24px;
  color: #182230;
}

.mail-meta {
  overflow-wrap: anywhere;
  margin: 0;
  color: #65758b;
  font-size: 14px;
}

.mail-meta + .mail-meta {
  margin-top: 6px;
}

.comparison-row {
  margin-bottom: 20px;
}

.decision-card,
.attachments-card {
  margin-bottom: 20px;
}

.tag-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.muted {
  color: #98a2b3;
}

.attachment-list {
  display: grid;
  gap: 10px;
}

.attachment-item {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  gap: 8px 12px;
  align-items: center;
  padding: 10px 12px;
  border: 1px solid #edf0f4;
  border-radius: 8px;
  background: #fafbfd;
}

.attachment-main {
  min-width: 0;
}

.attachment-main strong,
.attachment-main small {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.attachment-main small {
  margin-top: 3px;
  color: #65758b;
}

.attachment-preview {
  grid-column: 1 / -1;
  max-height: 4.8em;
  margin: 0;
  overflow: auto;
  color: #65758b;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.multimodal-card {
  margin-bottom: 20px;
}

.multimodal-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(280px, 420px);
  gap: 20px;
}

.visual-summary-text {
  margin: 0 0 16px;
  color: #182230;
  line-height: 1.6;
  white-space: pre-wrap;
}

.signal-groups {
  display: grid;
  gap: 12px;
}

.signal-group {
  display: grid;
  grid-template-columns: 88px minmax(0, 1fr);
  gap: 12px;
  align-items: start;
}

.signal-group > span {
  color: #65758b;
  font-size: 13px;
}

.signal-group div {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.signal-group small {
  color: #98a2b3;
}

.media-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(120px, 1fr));
  gap: 12px;
}

.media-item {
  border: 1px solid #edf0f4;
  border-radius: 8px;
  overflow: hidden;
  background: #fafbfd;
}

.media-preview,
.media-file {
  width: 100%;
  aspect-ratio: 4 / 3;
  object-fit: cover;
  background: #eef2f7;
}

.media-file {
  display: grid;
  place-items: center;
  color: #65758b;
  font-size: 32px;
}

.media-meta {
  padding: 10px;
}

.media-meta strong {
  display: block;
  font-size: 13px;
  color: #182230;
  overflow-wrap: anywhere;
}

.media-meta small {
  display: block;
  margin-top: 4px;
  color: #65758b;
}

.comparison-card {
  height: 100%;
}

.card-header {
  display: flex;
  align-items: center;
  gap: 12px;
}

.section-index {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  background: #edf3ff;
  color: #2563eb;
  font-size: 12px;
  font-weight: 800;
  flex-shrink: 0;
}

.card-header h3 {
  margin: 0;
  font-size: 16px;
  flex: 1;
}

.card-header small {
  color: #65758b;
  font-size: 12px;
}

.mail-body {
  min-height: 450px;
  max-height: 600px;
  overflow-y: auto;
  padding: 16px;
  background: #fafbfd;
  border: 1px solid #edf0f4;
  border-radius: 8px;
  white-space: pre-wrap;
  word-wrap: break-word;
  line-height: 1.6;
}

.mail-body.readonly {
  background: #f8fafc;
}

.draft-editor :deep(textarea) {
  min-height: 450px !important;
  max-height: 600px !important;
  font-family: inherit;
  line-height: 1.6;
}

.editor-actions {
  margin-top: 12px;
  display: flex;
  justify-content: flex-end;
}

.evidence-list {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.evidence-item {
  padding: 16px;
  background: #fafbfd;
  border: 1px solid #edf0f4;
  border-radius: 8px;
}

.evidence-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
}

.evidence-header strong {
  display: block;
  color: #182230;
  margin-bottom: 4px;
}

.evidence-header small {
  color: #65758b;
  font-size: 12px;
}

.action-card {
  position: sticky;
  top: 20px;
}
@media (max-width: 760px) {
  .mail-header {
    align-items: flex-start;
    flex-direction: column;
  }
  .mail-meta span {
    display: block;
    margin: 4px 0 !important;
    overflow-wrap: anywhere;
  }
  .comparison-row .el-col,
  .action-row .el-col {
    margin-bottom: 16px;
  }
  .mail-body,
  .draft-editor :deep(textarea) {
    min-height: 280px !important;
  }
  .card-header {
    flex-wrap: wrap;
  }
  .card-header small {
    width: 100%;
    margin-left: 40px;
    overflow-wrap: anywhere;
  }
  .multimodal-grid {
    grid-template-columns: 1fr;
  }
  .decision-details :deep(.el-descriptions__cell) {
    display: block;
  }
  .attachment-item {
    grid-template-columns: minmax(0, 1fr) auto;
  }
  .attachment-item .el-link {
    justify-self: end;
  }
  .signal-group {
    grid-template-columns: 1fr;
    gap: 6px;
  }
  .action-card {
    position: static;
  }
}
</style>
