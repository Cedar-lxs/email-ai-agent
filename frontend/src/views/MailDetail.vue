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

      <ReplyReview
        v-if="draftBody || loadedBody"
        :report="retrieval.reply_review"
        :assistance="retrieval.case_assistance"
        :edited="draftBody !== loadedBody"
      />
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
            <ManualDraft
              v-else-if="mailStatus === 'escalated' && redraftVersion && !addressWarning"
              :key="redraftVersion"
              :message-id="mail.message_id"
              :version="redraftVersion"
              :categories="redraftCategories"
              :disabled="busy"
              @saved="loadDetail"
              @stale="stale = true"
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

      <MailFeedback
        v-if="
          mail.message_id &&
          ['draft_ready', 'replied', 'rejected', 'escalated'].includes(mailStatus)
        "
        :key="[mail.message_id, mailStatus].join(':')"
        :message-id="mail.message_id"
        :status="mailStatus"
        @saved="faqCapture?.refresh()"
      />
      <FaqCapture
        v-if="mail.message_id && ['replied', 'escalated'].includes(mailStatus)"
        ref="faqCapture"
        :key="mail.message_id"
        :message-id="mail.message_id"
        :status="mailStatus"
      />

      <SimilarCases
        v-if="mail.message_id"
        :key="mail.message_id"
        :message-id="mail.message_id"
        compact
      />

      <el-card class="decision-card">
        <template #header>
          <div class="card-header">
            <span class="section-index">03</span>
            <h3>处理决策</h3>
            <small>处理过程摘要</small>
          </div>
        </template>
        <el-descriptions :column="2" border size="small" class="decision-details">
          <el-descriptions-item v-if="decision.manual_draft" label="人工起草" :span="2">
            {{ decision.manual_draft.actor }} · {{ decision.manual_draft.created_at }} · 原分类
            {{ decision.manual_draft.original_intent || '未分类' }}，重新识别为
            {{ decision.manual_draft.detected_intent }}，采用 {{ decision.manual_draft.intent }}
          </el-descriptions-item>
          <el-descriptions-item v-if="productApp" label="应用识别" :span="2">
            <div class="tag-list">
              <strong v-if="productApp.label">{{ productApp.label }}</strong>
              <span v-if="productApp.mentioned">客户提及 {{ productApp.mentioned }}</span>
              <el-tag v-if="productApp.needsConfirmation" type="warning" size="small">
                请确认设备与应用
              </el-tag>
            </div>
          </el-descriptions-item>
          <el-descriptions-item label="当前状态">
            <el-tag :type="getStatusType(summary.action)" size="small">
              {{ getStatusLabel(summary.action) }}
            </el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="本地知识">
            {{
              Number(
                decision.manual_draft?.local_knowledge_hits ?? decision.local_knowledge_hits ?? 0
              )
            }}
            条
          </el-descriptions-item>
          <el-descriptions-item label="联网检索">
            {{ webSearchUsage }}
          </el-descriptions-item>
          <el-descriptions-item label="媒体 / 附件">
            {{ Number(decision.media_count ?? media.length) }} /
            {{ Number(decision.attachment_count ?? attachments.length) }}
          </el-descriptions-item>
          <el-descriptions-item
            :label="decision.manual_draft ? '初次转人工原因' : '阻断原因'"
            :span="2"
          >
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
                      : '本地知识检索'
                  }}
                  <span v-if="retrieval.reranker?.status === 'applied'">
                    · 已应用{{
                      retrieval.reranker.provider === 'local' ? '本地规则' : '交叉编码器'
                    }}重排
                  </span>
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
                {{ decision.manual_draft ? '拒绝并退回人工' : '拒绝' }}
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
import MailFeedback from '@/components/MailFeedback.vue'
import FaqCapture from '@/components/FaqCapture.vue'
import ReplyReview from '@/components/ReplyReview.vue'
import ManualDraft from '@/components/ManualDraft.vue'
import SimilarCases from '@/components/SimilarCases.vue'
import {
  getDecisionSummary,
  getProductAppSummary,
  getStatusLabel,
  getStatusType,
  formatMailTime
} from '@/utils/mailDisplay'

const router = useRouter()
const route = useRoute()

// 分别标记加载、保存、审批、拒绝和删除进度，避免审核操作重叠。
const loading = ref(false)
const saving = ref(false)
const approving = ref(false)
const rejecting = ref(false)
const deleting = ref(false)
// 发生版本冲突或写入结果未知时阻止再次提交，重新加载详情后解除。
const stale = ref(false)
// 后端返回的草稿版本，所有写操作都携带该版本供并发校验。
const draftVersion = ref(null)
// 转人工邮件的版本与可选技术分类，只用于生成新草稿，不具备批准权限。
const redraftVersion = ref('')
const redraftCategories = ref([])
// recipient 为实际投递目标，replyTo 保留原件声明的回复地址供核对。
const recipient = ref('')
const replyTo = ref('')
// 地址解析或一致性检查未通过时的提示，非空会阻止批准。
const addressWarning = ref('')
// 原件可用时才展示下载入口。
const originalAvailable = ref(false)
// 任一操作进行中或草稿已过期时，禁用进一步写入。
const busy = computed(
  () =>
    loading.value ||
    saving.value ||
    approving.value ||
    rejecting.value ||
    deleting.value ||
    stale.value
)
// 只有地址明确且持有草稿版本时才能继续审批。
const canApprove = computed(
  () => !busy.value && !addressWarning.value && !!recipient.value && !!draftVersion.value
)

// 当前来信与可编辑的回复正文分开保存。
const mail = ref(null)
const draftBody = ref('')
const loadedBody = ref('') // 加载时的原文，保存编辑后仍要提示复核已失效
const faqCapture = ref(null) // 评价保存后刷新本封邮件的候选知识状态
// 拒绝当前草稿时必须提交的审核意见。
const rejectReason = ref('')
// 生成回复时采用的检索记录，供审核人核对引用依据。
const retrieval = ref({})
// 仅使用这封邮件起草时记录的应用信息，历史邮件不按当前规则重新推断。
const productApp = computed(() => getProductAppSummary(retrieval.value.product_app))
// 媒体文件清单和模型从中识别的设备信息、故障与风险。
const media = ref([])
const multimodal = ref({})
// AI 初始决策及其阻断原因，与后续实际投递状态分别记录。
const decision = ref({})
// 历史邮件可能没有记录搜索服务，避免用当前服务名称回填旧记录。
const webSearchUsage = computed(() => {
  if (decision.value.manual_draft || !decision.value.used_web_search) return '未使用'
  return retrieval.value.provider === 'tavily' ? '已使用 Tavily' : '已使用'
})
// 投递账本中的最新状态优先于历史分流结果。
const deliveryStatus = ref('')
// 优先展示投递状态，尚无投递时使用来信处理状态。
const mailStatus = computed(() => deliveryStatus.value || mail.value?.status)
// 准备发送和正在发送都属于投递中，结果待确认时需单独核查。
const sending = computed(() => ['prepared', 'sending'].includes(mailStatus.value))
// 根据实际投递进度区分草稿、投递正文和已发送内容。
const replyHeading = computed(() => {
  if (mailStatus.value === 'replied') return '已发送正文'
  if (sending.value || mailStatus.value === 'awaiting_confirmation') return '投递正文'
  return '回复草稿'
})
// 结合初始决策和最新状态生成供审核人查看的处理摘要。
const summary = computed(() => getDecisionSummary(decision.value, mailStatus.value))
// 可供下载的附件及其内容提取状态。
const attachments = ref([])

// 保留已有的 Re: 前缀，避免回复标题重复添加前缀。
const replySubject = computed(() => {
  if (!mail.value) return ''
  const subject = mail.value.subject || ''
  return subject.startsWith('Re:') ? subject : `Re: ${subject}`
})

// 有媒体文件或已有识别结果时即可展示多模态信息。
const hasMultimodalData = computed(() => {
  return media.value.length > 0 || Object.keys(multimodal.value || {}).length > 0
})

// 将设备属性、连接状态和风险按标签分组，供审核人逐项核对。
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

// 只展示能够识别的交换机管理类型，未知类型留空。
const switchTypeLabel = (type) => {
  if (type === 'managed') return '管理型交换机'
  if (type === 'unmanaged') return '非管理型交换机'
  return ''
}

// 为管理型和非管理型交换机选择不同的标签颜色。
const switchTypeTag = (type) => {
  if (type === 'managed') return 'primary'
  if (type === 'unmanaged') return 'success'
  return ''
}

// 按路由邮件标识同步原文、草稿、地址核对结果和生成依据。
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
    loadedBody.value = draftBody.value
    draftVersion.value = data.draft_version
    redraftVersion.value = data.redraft_version || ''
    redraftCategories.value = data.redraft_categories || []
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

// 投递待确认时重新读取详情，版本冲突或请求结果不明时禁止重复提交。
const handleConflict = async (error) => {
  if (error?.response?.data?.status === 'awaiting_confirmation') {
    deliveryStatus.value = 'awaiting_confirmation'
    await loadDetail()
  } else if (error?.response?.status === 409 || !error?.response || error.response.status >= 500) {
    // 不覆盖未保存的本地修改，也不允许持有旧版本的页面再次发信。
    stale.value = true
  }
}

// 保存当前编辑内容，成功后同步服务端返回的正文和新版本。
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

// 检查正文并请审核人确认实际收件地址，再提交审批和投递请求。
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

// 检查拒绝原因，按当前草稿版本登记拒绝结果。
const handleReject = async () => {
  if (busy.value) return
  if (!rejectReason.value.trim()) {
    ElMessage.warning('请填写拒绝原因')
    return
  }

  rejecting.value = true
  try {
    const result = await mailApi.reject(
      mail.value.message_id,
      rejectReason.value,
      draftVersion.value
    )
    if (result.status === 'escalated') {
      ElMessage.success('已退回原人工工单，保留负责人和跟进记录')
      rejectReason.value = ''
      await loadDetail()
      return
    }
    ElMessage.success('草稿已拒绝')
    router.push('/mails')
  } catch (error) {
    await handleConflict(error)
  } finally {
    rejecting.value = false
  }
}

// 按当前邮件标识和草稿版本提交删除，成功后回到列表。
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

// 返回浏览器上一页，保留用户原来的访问路径。
const goBack = () => {
  router.back()
}

// 按 MIME 类型判断文件能否进入图片预览。
const isPreviewImage = (item) => {
  return String(item.content_type || '').startsWith('image/')
}

// 使用当前邮件和媒体标识构造受会话保护的预览地址。
const mediaPreviewUrl = (item) => {
  return mailApi.mediaUrl(mail.value?.message_id, item.media_id)
}

// 根据附件清单中的标识构造下载链接。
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

// 将文件字节数换算为 B、KB 或 MB，较大单位保留一位小数。
const formatSize = (size) => {
  const value = Number(size || 0)
  if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KB`
  return `${value} B`
}

// 将附件提取状态转换为中文说明，区分只读到元数据和提取失败。
const attachmentStatusLabel = (status) =>
  ({
    extracted: '已提取',
    metadata_only: '仅元数据',
    extraction_failed: '提取失败',
    not_extracted: '未提取'
  })[status] || '未提取'

// 按提取结果设置提示颜色，便于识别尚需人工查看的附件。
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
