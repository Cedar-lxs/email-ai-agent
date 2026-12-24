<template>
  <el-card class="faq-card" shadow="never" v-loading="loading">
    <header>
      <div>
        <h2>
          候选 FAQ
          <span>{{ faqStatuses[status] }} {{ total }}</span>
        </h2>
        <p>从好评回复和人工结案中归纳技术问题。复核入库后，AI 才能检索使用。</p>
      </div>
      <div class="actions">
        <el-select v-model="status" aria-label="审核状态" @change="load(1)">
          <el-option
            v-for="(label, value) in faqStatuses"
            :key="value"
            :value="value"
            :label="label"
          />
        </el-select>
        <el-button :icon="Refresh" @click="load(page)">刷新</el-button>
      </div>
    </header>
    <p class="empty" v-if="loadFailed">候选列表加载失败，请刷新重试。</p>
    <p class="empty" v-else-if="!loading && !items.length">
      暂无{{ faqStatuses[status] }}的候选{{
        status === 'pending' ? '，也可从已回复的邮件详情手动提名。' : '。'
      }}
    </p>
    <el-table v-else :data="items" row-key="id">
      <el-table-column label="技术问题" min-width="220">
        <template #default="{ row }">
          <strong>{{ row.article.title || '待补充标题' }}</strong>
          <p>{{ row.article.standard_question || '待补充问题' }}</p>
        </template>
      </el-table-column>
      <el-table-column label="来源" width="122">
        <template #default="{ row }">{{ faqOrigins[row.origin] }}</template>
      </el-table-column>
      <el-table-column label="分类" min-width="116">
        <template #default="{ row }">{{ row.article.category }}</template>
      </el-table-column>
      <el-table-column prop="updated_at" label="更新时间" min-width="176" />
      <el-table-column label="操作" width="96" fixed="right">
        <template #default="{ row }">
          <el-button link type="primary" @click="open(row)">
            {{ row.status === 'pending' ? '复核' : '查看' }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-pagination
      v-if="total > pageSize"
      :current-page="page"
      :page-size="pageSize"
      :total="total"
      layout="prev, pager, next"
      @current-change="load"
    />
    <el-dialog
      v-model="visible"
      :title="editable ? '复核候选 FAQ' : '候选 FAQ 记录'"
      width="min(720px, 94vw)"
      :show-close="!busy"
      :close-on-click-modal="false"
      :close-on-press-escape="!busy"
      append-to-body
    >
      <div v-if="current">
        <el-alert
          v-if="editable"
          type="info"
          :closable="false"
          title="内容仅由本地规则归纳，请核实问题与解决步骤。不要填写客户姓名、联系方式、设备标识、凭据或内部备注。"
        />
        <p v-else-if="current.filename">发布文件 {{ current.filename }}</p>
        <el-link
          v-if="editable"
          type="primary"
          :href="'/api/faq-candidates/' + current.id + '/source'"
          target="_blank"
          rel="noopener noreferrer"
        >
          在新标签页核对原始案例
        </el-link>
        <el-form class="faq-fields" label-position="top" :disabled="!editable || !!busy">
          <el-form-item
            v-for="field in faqFields"
            :key="field.key"
            :label="field.label"
            :class="{ wide: field.rows }"
            required
          >
            <el-select v-if="field.key === 'category'" v-model="draft.category">
              <el-option v-for="item in categories" :key="item" :label="item" :value="item" />
            </el-select>
            <el-input
              v-else
              v-model="draft[field.key]"
              :type="field.key === 'english_reply' ? 'textarea' : 'text'"
              :rows="field.rows"
              :maxlength="field.limit"
              placeholder="请核实并补充"
            />
          </el-form-item>
          <el-form-item class="wide" label="处理步骤（每行一步，可选）">
            <el-input
              type="textarea"
              v-model="draft.general_steps"
              :rows="3"
              placeholder="最多 20 步，每步不超过 500 字"
            />
          </el-form-item>
        </el-form>
        <el-checkbox v-if="editable" v-model="confirmed" :disabled="!!busy" class="confirmation">
          我已核实技术内容，确认无客户隐私和内部机密，同意加入知识库。
        </el-checkbox>
      </div>
      <template #footer>
        <div class="actions" v-if="editable">
          <el-button
            type="danger"
            plain
            :loading="busy === 'reject'"
            :disabled="!!busy"
            @click="review('reject')"
          >
            拒绝
          </el-button>
          <el-button :disabled="!!busy" @click="visible = false">取消</el-button>
          <el-button :loading="busy === 'save'" :disabled="!!busy" @click="review('save')">
            保存草稿
          </el-button>
          <el-button
            type="primary"
            :loading="busy === 'publish'"
            :disabled="!!busy || !faqReady(draft, confirmed)"
            @click="review('publish')"
          >
            确认入库
          </el-button>
        </div>
      </template>
    </el-dialog>
  </el-card>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Refresh } from '@element-plus/icons-vue'
import { faqApi } from '@/api/faqCandidates'
import {
  faqDraft,
  faqFields,
  faqOrigins,
  faqPayload,
  faqReady,
  faqStatuses
} from '@/utils/faqCandidates'

const emit = defineEmits(['published']) // 通知知识库刷新文件和索引统计。
const status = ref('pending') // 当前审核状态筛选。
const page = ref(1) // 当前展示页码。
const pageSize = ref(10) // 实际页容量由后端返回。
const total = ref(0) // 当前状态下的总数。
const items = ref([]) // 本页待处理或历史记录。
const categories = ref([]) // 服务端支持的知识分类。
const loading = ref(false) // 表格加载标记。
const loadFailed = ref(false) // 区分接口失败和真实的空列表。
const current = ref(null) // 打开对话框时的候选及版本快照。
const draft = ref({}) // 未提交的本地编辑内容。
const visible = ref(false) // 是否正在复核或查看记录。
const editable = computed(() => current.value?.status === 'pending') // 历史记录只读。
const confirmed = ref(false) // 每次改动后都要求重新确认。
const busy = ref('') // 正在执行的审核动作，避免重复提交。
let sequence = 0 // 丢弃较早筛选请求的迟到响应。

// 更新展示页，仅在最后一条被处理时回退到仍有记录的一页。
async function load(target) {
  const id = ++sequence
  loading.value = true
  loadFailed.value = false
  try {
    const data = await faqApi.list(status.value, target)
    if (id !== sequence) return
    if (!data.items.length && target > 1)
      return load(Math.max(1, Math.ceil(data.total / data.page_size)))
    page.value = data.page
    pageSize.value = data.page_size
    total.value = data.total
    items.value = data.items
    categories.value = data.categories
  } catch {
    if (id !== sequence) return
    loadFailed.value = true
    total.value = 0
    items.value = []
  } finally {
    if (id === sequence) loading.value = false
  }
}

// 编辑器总是使用单独副本，取消不会影响列表内的原记录。
function open(row) {
  current.value = row
  draft.value = faqDraft(row)
  confirmed.value = false
  visible.value = true
}

// 仅在明确确认后发布或拒绝，失败保留编辑内容，冲突时要求刷新版本。
async function review(action) {
  if (
    busy.value ||
    !editable.value ||
    (action === 'publish' && !faqReady(draft.value, confirmed.value))
  )
    return
  busy.value = action
  try {
    if (action === 'reject') {
      await ElMessageBox.confirm(
        '拒绝后将保留审核记录，同一案例不会再次自动提名。',
        '拒绝候选 FAQ',
        {
          confirmButtonText: '确认拒绝',
          cancelButtonText: '取消',
          type: 'warning'
        }
      )
    }
    const payload = faqPayload(action, current.value, draft.value, confirmed.value)
    const row = await faqApi.review(current.value.id, action, payload)
    visible.value = false
    ElMessage.success(action === 'save' ? '候选草稿已保存' : '候选 FAQ ' + faqStatuses[row.status])
    if (action === 'publish') emit('published')
    await load(page.value)
  } catch (error) {
    // 发布失败可能已保存新草稿版本，列表同步后可关闭窗口重新打开。
    if ([409, 503].includes(error.response?.status)) await load(page.value)
  } finally {
    busy.value = ''
  }
}

watch(
  draft,
  () => {
    confirmed.value = false
  },
  { deep: true }
)
onMounted(() => load(1))
</script>

<style scoped>
.faq-card {
  margin-bottom: 20px;
}
header,
.actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  justify-content: space-between;
}
.actions {
  justify-content: flex-end;
}
.actions .el-button {
  margin: 0;
}
header .el-select {
  width: 116px;
}
h2 {
  margin: 0;
  font-size: 18px;
  color: #182230;
}
h2 span {
  margin-left: 6px;
  padding: 3px 9px;
  font-size: 12px;
  background: #eff6ff;
  color: #1d4ed8;
  border-radius: 12px;
}
p {
  margin: 6px 0 0;
  color: #667085;
  font-size: 13px;
}
.empty {
  padding-top: 12px;
  border-top: 1px solid #e4e7ec;
}
.el-table,
.el-pagination,
.empty {
  margin-top: 16px;
}
.faq-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  column-gap: 16px;
  margin-top: 14px;
  max-height: 54vh;
  overflow-y: auto;
  padding: 2px 8px 2px 2px;
}
.wide {
  grid-column: 1 / -1;
}
.confirmation {
  margin-top: 12px;
  white-space: normal;
  height: auto;
}
@media (max-width: 620px) {
  .faq-fields {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
