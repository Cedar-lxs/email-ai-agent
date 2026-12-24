<template>
  <section class="mail-feedback" aria-label="AI 处理反馈" :aria-busy="busy">
    <header>
      <h3>AI 处理反馈</h3>
      <span>仅供内部复盘，保存后不会发送邮件或改变审核状态。</span>
    </header>
    <p v-if="error" role="alert">
      {{ error }}
      <el-button v-if="!statusChanged" link type="primary" :disabled="busy" @click="load(true)">
        重新读取
      </el-button>
    </p>
    <p v-if="!detail && busy" role="status">正在读取反馈…</p>
    <template v-if="detail">
      <div class="feedback-form">
        <el-select
          v-model="code"
          aria-label="主要反馈"
          placeholder="请选择一项主要反馈"
          :disabled="busy || statusChanged"
        >
          <el-option
            v-for="item in detail.options"
            :key="item.code"
            :value="item.code"
            :label="item.label"
          />
        </el-select>
        <el-input
          v-model="note"
          type="textarea"
          aria-label="内部备注"
          placeholder="可选备注，例如需核对产品版本。请勿填写客户隐私或密码。"
          :autosize="{ minRows: 1, maxRows: 4 }"
          maxlength="500"
          show-word-limit
          :disabled="busy || statusChanged"
        />
        <el-button
          type="primary"
          plain
          :disabled="!payload || !!error"
          :loading="busy"
          @click="save"
        >
          {{ detail.current ? '更新反馈' : '保存反馈' }}
        </el-button>
      </div>
      <div v-if="detail.current" class="record">
        <strong>已保存 · {{ detail.current.label }}</strong>
        <span>{{ detail.current.actor }} · {{ detail.current.created_at }}</span>
        <span v-if="detail.current.note && detail.current.note !== note">
          {{ detail.current.note }}
        </span>
      </div>
      <details v-if="detail.history.length">
        <summary>查看最近 {{ detail.history.length }} 次历史反馈</summary>
        <div v-for="row in detail.history" :key="row.version" class="record">
          <strong>{{ row.label }}</strong>
          <span>{{ row.actor }} · {{ row.created_at }}</span>
          <span v-if="row.note">{{ row.note }}</span>
        </div>
      </details>
    </template>
  </section>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import request from '@/utils/request'
import { feedbackPayload } from '@/utils/feedback'

// 父页面按邮件编号和处理状态重建组件，切换邮件不会沿用上一封的输入。
const emit = defineEmits(['saved']) // 保存成功后让详情页查询候选知识是否已生成
const props = defineProps({
  messageId: { type: String, required: true }, // 当前邮件唯一编号。
  status: { type: String, required: true } // 页面所展示的审核或处理状态。
})
const detail = ref(null) // 服务端的当前评价、历史、可用标签及版本号。
const code = ref('') // 当前选择的主标签。
const note = ref('') // 编辑中的内部备注。
const busy = ref(false) // 读取或提交期间禁止并发修改。
const error = ref('') // 需要重新读取或刷新页面的原因。
// 客服读到的邮件状态与最新处理进度不一致时，必须先核对邮件详情。
const statusChanged = computed(() => detail.value && detail.value.status !== props.status)
// 当前输入通过校验且不同于已保存内容时才启用提交。
const payload = computed(() => feedbackPayload(props, detail.value, code.value, note.value))

// 首次读取填入已保存的评价，冲突后重新读取时保留仍适用的本地输入。
async function load(keepInput = false) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  const preserve = keepInput && detail.value
  try {
    const response = await request.get('/feedback', { params: { message_id: props.messageId } })
    detail.value = response
    if (statusChanged.value) {
      error.value = '邮件状态已变化，请刷新邮件详情后再评价。'
    } else if (!preserve) {
      code.value = response.options.some((item) => item.code === response.current?.code)
        ? response.current.code
        : ''
      note.value = response.current?.note || ''
    }
  } catch {
    error.value = '反馈未能读取，请重试。'
  } finally {
    busy.value = false
  }
}

// 单独保存反馈，遇到并发修改或请求结果未知时先让用户核对最新记录。
async function save() {
  if (!payload.value || busy.value || error.value) return
  busy.value = true
  try {
    detail.value = await request.post('/feedback', payload.value)
    emit('saved')
    note.value = detail.value.current.note
    ElMessage.success('反馈已保存')
  } catch (failure) {
    if (failure.response?.status !== 400) {
      error.value = '请重新读取并核对最新反馈。当前输入将保留。'
    }
  } finally {
    busy.value = false
  }
}
onMounted(load)
</script>

<style scoped>
.mail-feedback {
  margin-bottom: 20px;
  padding: 16px 20px;
  border: 1px solid #dfe6ec;
  border-radius: 10px;
  background: white;
  color: #52677e;
  font-size: 13px;
}
header,
.record {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px 14px;
  overflow-wrap: anywhere;
}
h3 {
  margin: 0;
  font-size: 16px;
  color: #182230;
}
.feedback-form {
  display: grid;
  grid-template-columns: minmax(185px, 23%) minmax(0, 1fr) auto;
  gap: 10px;
  margin-top: 12px;
}
.record,
details {
  margin-top: 10px;
}
strong {
  color: #12695c;
}
summary {
  cursor: pointer;
}
[role='alert'] {
  color: #ad4b14;
}
@media (max-width: 760px) {
  .feedback-form {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
