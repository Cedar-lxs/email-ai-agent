<template>
  <section class="redraft" aria-labelledby="redraft-title" :aria-busy="working">
    <h3 id="redraft-title">为技术问题重新起草</h3>
    <p>AI 会重新分析本次来信并查找本地资料。若初次分类有误，可指定技术类别。</p>
    <el-select
      v-model="intent"
      aria-label="重新起草的技术分类"
      placeholder="由 AI 重新识别分类"
      clearable
      :disabled="working || disabled"
    >
      <el-option v-for="option in categories" :key="option" :label="option" :value="option" />
    </el-select>
    <p class="hint">成功后工单将转为待审核，须人工批准才能发送。资料不足时保留人工工单。</p>
    <el-button type="primary" :loading="working" :disabled="disabled" @click="generate">
      {{ working ? '正在分析和检索…' : '生成待审核草稿' }}
    </el-button>
    <p v-if="notice" role="alert" class="notice">{{ notice }}</p>
  </section>
</template>

<script setup>
import { onBeforeUnmount, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { mailApi } from '@/api/mail'

const props = defineProps({
  messageId: { type: String, required: true }, // 锁定当前操作的原邮件。
  version: { type: String, required: true }, // 服务端返回的工单快照，过期时需要刷新。
  categories: { type: Array, required: true }, // 允许人工更正的技术类别。
  disabled: Boolean // 详情加载、审核或版本过期时禁止提交。
})
// 保存成功后重新载入正文，冲突或请求中断时交给父页提示刷新。
const emit = defineEmits(['saved', 'stale'])
const intent = ref('') // 空值表示接受本轮模型识别的分类。
const working = ref(false) // 模型请求尚未结束时禁止重复点击。
const notice = ref('') // 原因保留在操作区，方便客服继续处理。
const progress = new AbortController() // 仅控制当前详情页的请求，避免旧任务回写新邮件。
onBeforeUnmount(() => progress.abort())

// 只提交原件版本和分类，不传递发送参数。长请求中断时先核对状态再操作。
async function generate() {
  if (props.disabled || working.value) return
  working.value = true
  notice.value = ''
  try {
    await mailApi.redraft(props.messageId, props.version, intent.value || '', progress.signal)
    if (progress.signal.aborted) return
    ElMessage.success('已生成待审核草稿，请核对内容和收件地址')
    emit('saved')
  } catch (error) {
    if (progress.signal.aborted) return
    notice.value = error.response?.data?.error || '生成结果未知，请刷新核对后再操作。'
    if (!error.response || [404, 409].includes(error.response.status)) emit('stale')
  } finally {
    working.value = false
  }
}
</script>

<style scoped>
.redraft {
  display: grid;
  justify-items: start;
  gap: 14px;
  padding: 20px;
  border-radius: 8px;
  background: var(--el-fill-color-lighter);
}
.redraft :is(h3, p) {
  margin: 0;
  line-height: 1.65;
}
.redraft .el-select {
  width: min(100%, 320px);
}
.hint {
  color: var(--el-text-color-regular);
}
.notice {
  color: var(--el-color-danger);
}
</style>
