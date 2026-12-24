<template>
  <div class="filters-page">
    <header>
      <div>
        <span class="eyebrow">MAIL FILTERS</span>
        <h1>邮件过滤箱</h1>
      </div>
      <el-button :icon="Refresh" :loading="box.loading" :disabled="box.saving" @click="refresh()">
        刷新
      </el-button>
    </header>

    <el-alert
      v-if="box.failed"
      type="error"
      show-icon
      :closable="false"
      title="无法加载过滤记录，请刷新重试。"
    />
    <div v-else class="panels" v-loading="box.loading">
      <section aria-label="已过滤邮件">
        <div class="section-title">
          <h2>
            已过滤邮件
            <span>{{ box.total }}</span>
          </h2>
          <form class="search" role="search" @submit.prevent="refresh(1)">
            <el-input
              v-model="box.query"
              :prefix-icon="Search"
              clearable
              maxlength="200"
              placeholder="搜索发件地址或主题"
              aria-label="发件地址或主题"
              @clear="refresh(1)"
            />
            <el-button :disabled="box.saving" native-type="submit">查询</el-button>
          </form>
        </div>
        <p class="hint">恢复只对所选邮件生效。新件转交人工，历史邮件保留原状态。</p>
        <el-empty
          v-if="!box.items.length"
          :image-size="72"
          :description="box.query ? '没有匹配的邮件' : '暂无过滤邮件'"
        />
        <ul v-else>
          <li v-for="mail in box.items" :key="mail.source + ':' + mail.id" class="mail-row">
            <div class="mail">
              <el-tag size="small" :type="mail.reason === 'facebook' ? 'info' : 'warning'">
                {{ reasons[mail.reason] || '已过滤' }}
              </el-tag>
              <strong>{{ mail.subject || '未保留主题' }}</strong>
              <div class="meta">
                <span>{{ mail.sender || '未保留发件人' }}</span>
                <time>{{ mail.received_at?.slice(0, 16) || '时间未知' }}</time>
              </div>
            </div>
            <div v-if="mail.recoverable" class="actions">
              <el-button
                text
                size="small"
                :disabled="previewing || box.saving"
                @click="preview(mail)"
              >
                预览
              </el-button>
              <el-button
                type="primary"
                plain
                size="small"
                :disabled="box.saving"
                @click="restore(mail)"
              >
                恢复
              </el-button>
            </div>
            <span class="expired" v-else>
              原件已过期
              <br />
              请查原邮箱
            </span>
          </li>
        </ul>
        <footer v-if="box.total > box.pageSize">
          <el-pagination
            :current-page="box.page"
            :page-size="box.pageSize"
            :total="box.total"
            :disabled="box.saving"
            layout="prev, pager, next"
            :pager-count="5"
            @current-change="refresh"
          />
        </footer>
      </section>

      <aside aria-label="收件过滤规则">
        <h2>
          收件规则
          <span>{{ box.rules.length }}</span>
        </h2>
        <p>内置规则会过滤 Facebook 平台来信和营销广告。新增或移除规则只对后续收件生效。</p>
        <form @submit.prevent="addRule">
          <el-select
            v-model="kind"
            aria-label="规则类型"
            :disabled="box.saving"
            @change="value = ''"
          >
            <el-option v-for="(label, key) in types" :key="key" :label="label" :value="key" />
          </el-select>
          <el-input
            v-model="value"
            :disabled="box.saving"
            :maxlength="kind === 'keyword' ? 80 : 254"
            :placeholder="kind === 'keyword' ? '如 展位预订' : 'name@example.com'"
            aria-label="规则内容"
          />
          <p>{{ descriptions[kind] }}</p>
          <el-button type="primary" :disabled="!value.trim() || box.saving" native-type="submit">
            添加规则
          </el-button>
        </form>
        <ul v-if="box.rules.length">
          <li class="rule" v-for="rule in box.rules" :key="rule.id">
            <div>
              <el-tag size="small" :type="colors[rule.kind]">{{ types[rule.kind] }}</el-tag>
              <strong>{{ rule.value }}</strong>
            </div>
            <el-button
              text
              type="danger"
              size="small"
              :disabled="box.saving"
              @click="removeRule(rule)"
            >
              移除
            </el-button>
          </li>
        </ul>
        <p v-else>尚未添加自定义规则。</p>
      </aside>
    </div>
    <el-dialog
      v-model="showPreview"
      title="过滤邮件预览"
      width="min(680px, 92vw)"
      destroy-on-close
      @closed="detail = null"
    >
      <div v-if="detail" class="preview">
        <strong>{{ detail.subject || '无主题' }}</strong>
        <p>{{ detail.sender || '发件人未知' }}</p>
        <pre>{{ detail.body || '没有可显示的文本，请查阅原邮箱。' }}</pre>
        <p v-if="detail.truncated">仅展示前 4,000 字，请在原邮箱查看全文。</p>
      </div>
    </el-dialog>
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Refresh, Search } from '@element-plus/icons-vue'
import { mailFiltersApi } from '@/api/mailFilters'
import { useMailFilters } from '@/utils/mailFilters'

// 过滤箱保留原始判断原因。没有原始分类的旧队列记录单独标识。
const reasons = {
  facebook: 'Facebook 平台',
  promotion: '营销推广',
  blocked_sender: '发件人黑名单',
  keyword: '自定义关键词',
  legacy: '旧版过滤记录'
}
// 可维护的规则类型与对应标签样式。
const types = { allow: '发件人白名单', block: '发件人黑名单', keyword: '过滤关键词' }
const colors = { allow: 'success', block: 'danger', keyword: 'warning' }
// 输入提示说明各类规则的作用范围和优先顺序。
const descriptions = {
  allow: '精确匹配完整邮箱，优先于内置规则和关键词。邮件仍须通过安全和审核检查。',
  block: '仅过滤该完整邮箱的来信，不影响同一域名的其他地址。',
  keyword: '匹配新主题或本次正文开头的连续文字，不区分英文大小写。建议使用明确的推广短语。'
}
const kind = ref('allow') // 当前选中的规则类型
const value = ref('') // 待添加的邮箱或字面关键词
const { box, refresh, commit } = useMailFilters(mailFiltersApi) // 列表状态、刷新与提交入口

const showPreview = ref(false) // 控制过滤邮件预览窗口
const previewing = ref(false) // 同一时刻只允许请求一封邮件
const detail = ref(null) // 短时保存选中邮件的纯文本摘要，关闭时清空

// 预览仅呈现经过身份校验的纯文本，不执行邮件代码，也不请求远程资源。
async function preview(mail) {
  if (previewing.value) return
  previewing.value = true
  try {
    detail.value = await mailFiltersApi.preview(mail)
    showPreview.value = true
  } catch {
    // 本地原件可能刚刚过期，重新同步列表。
    await refresh()
  } finally {
    previewing.value = false
  }
}

// 以纯文本展示确认内容，邮件主题和规则内容均不解释为 HTML。
function confirmAction(message, title, button) {
  return ElMessageBox.confirm(message, title, {
    confirmButtonText: button,
    cancelButtonText: '取消',
    type: 'warning'
  }).then(
    () => true,
    () => false
  )
}

// 恢复单封邮件，不自动添加白名单，也不会调用发送接口。
async function restore(mail) {
  const target = mail.source === 'job' ? '转交人工处理' : '恢复原有状态和可见性'
  if (
    !(await confirmAction(
      '将「' + (mail.subject || '此邮件') + '」' + target + '。不会自动发送回复。',
      '恢复邮件',
      '确认恢复'
    ))
  )
    return
  if (await commit(() => mailFiltersApi.restore(mail)))
    ElMessage.success('已恢复，可在邮件列表查看')
}

// 提交前确认新规则，成功后清空输入，失败时保留待修正的内容。
async function addRule() {
  const term = value.value.trim()
  if (
    !term ||
    !(await confirmAction(
      '添加「' + term + '」到' + types[kind.value] + '。' + descriptions[kind.value],
      '添加规则',
      '确认添加'
    ))
  )
    return
  if (await commit(() => mailFiltersApi.addRule(kind.value, term))) {
    value.value = ''
    ElMessage.success('规则已生效')
  }
}

// 移除规则前提示历史记录不会改变，保留人工逐封恢复入口。
async function removeRule(rule) {
  if (
    !(await confirmAction(
      '移除「' + rule.value + '」后，已过滤的邮件仍保留在过滤箱。',
      '移除规则',
      '确认移除'
    ))
  )
    return
  if (await commit(() => mailFiltersApi.removeRule(rule.id))) ElMessage.success('规则已移除')
}

onMounted(() => refresh())
</script>

<style scoped>
.actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px;
  flex-shrink: 0;
}
.actions .el-button {
  margin: 0;
}
.preview {
  overflow-wrap: anywhere;
}
.preview pre {
  max-height: 50vh;
  overflow-y: auto;
  white-space: pre-wrap;
  font: inherit;
  line-height: 1.7;
}
.filters-page {
  max-width: 1600px;
  color: #182230;
}
header,
.section-title,
.search,
li,
footer,
.meta {
  display: flex;
  gap: 10px;
  align-items: center;
}
header,
.section-title,
li {
  justify-content: space-between;
}
header {
  margin-bottom: 22px;
}
.eyebrow {
  font-size: 11px;
  color: #2563eb;
  font-weight: 800;
  letter-spacing: 0.14em;
}
h1 {
  margin: 5px 0 0;
  font-size: 28px;
}
h2 {
  font-size: 17px;
  margin: 0;
}
h2 span {
  font-size: 13px;
  margin-left: 6px;
  border-radius: 6px;
  padding: 2px 7px;
  background: #e8f1ff;
  color: #1f5bc4;
}
.panels {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(290px, 30%);
  gap: 18px;
  align-items: start;
}
section,
aside {
  background: white;
  padding: 20px;
  border: 1px solid #dfe5ed;
  border-radius: 10px;
}
.section-title,
.meta {
  flex-wrap: wrap;
}
.meta,
p,
.expired {
  font-size: 13px;
  color: #66758a;
  line-height: 1.6;
}
p {
  margin: 12px 0;
}
.search {
  max-width: 100%;
}
.meta {
  margin-top: 5px;
  gap: 4px 14px;
}
ul {
  list-style: none;
  padding: 0;
  margin: 14px 0 0;
}
li {
  border-top: 1px solid #e7ebf1;
  font-size: 14px;
  padding: 14px 0;
}
li > div {
  min-width: 0;
  overflow-wrap: anywhere;
}
li .el-tag {
  margin-right: 8px;
  vertical-align: middle;
}
strong {
  font-weight: 500;
  line-height: 1.6;
}
.expired {
  flex-shrink: 0;
  text-align: right;
}
aside form {
  display: grid;
  gap: 10px;
}
aside form p {
  margin: 0;
}
aside ul {
  max-height: 460px;
  overflow-y: auto;
}
footer {
  justify-content: flex-end;
  padding-top: 12px;
}
@media (max-width: 1050px) {
  .panels {
    grid-template-columns: minmax(0, 1fr);
  }
  aside ul {
    max-height: none;
  }
}
@media (max-width: 540px) {
  .actions {
    max-width: 60px;
  }
  section,
  aside {
    padding: 14px;
  }
  footer {
    overflow-x: auto;
    justify-content: flex-start;
  }
}
</style>
