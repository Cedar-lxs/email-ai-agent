<template>
  <div v-if="state?.eligible" class="faq-capture">
    <span v-if="state.status">候选 FAQ · {{ faqStatuses[state.status] }}</span>
    <el-button v-else plain size="small" type="primary" :loading="saving" @click="capture">
      提取候选 FAQ
    </el-button>
    <router-link v-if="state.status === 'pending'" to="/knowledge">前往复核</router-link>
    <span v-else-if="!state.status">仅归纳通用技术信息，需人工复核后入库</span>
    <el-button
      :icon="Refresh"
      text
      size="small"
      aria-label="刷新候选状态"
      :disabled="saving"
      @click="refresh"
    />
  </div>
</template>

<script setup>
import { onBeforeUnmount, ref, watch } from 'vue'
import { Refresh } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { faqApi } from '@/api/faqCandidates'
import { faqStatuses } from '@/utils/faqCandidates'

const props = defineProps({
  messageId: { type: String, required: true }, // 当前详情页的原件编号。
  status: { type: String, required: true } // 邮件处理状态，变化后重新判断资格。
})
const state = ref(null) // 服务端核验的提名资格和已有候选状态。
const saving = ref(false) // 提名期间禁用重复提交。
let active // 可取消上一次查询，避免切换邮件时短暂显示旧状态。

// 详情页和工单状态更新时仅检查资格，不触发提取。
async function refresh() {
  active?.abort()
  const controller = new AbortController()
  active = controller
  state.value = null
  if (!props.messageId || !['replied', 'escalated'].includes(props.status)) return
  try {
    const current = await faqApi.availability(props.messageId, controller.signal)
    if (!controller.signal.aborted) state.value = current
  } catch {
    // 统一请求层处理网络错误，资格未知时隐藏入口。
  }
}

// 明确提名后才创建待审记录，已有候选直接显示原状态。
async function capture() {
  if (saving.value || !state.value?.eligible || state.value.status) return
  const key = props.messageId
  saving.value = true
  try {
    const row = await faqApi.capture(key)
    if (props.messageId !== key) return
    state.value = { eligible: true, status: row.status }
    ElMessage.success('候选 FAQ · ' + faqStatuses[row.status])
  } catch {
    await refresh()
  } finally {
    saving.value = false
  }
}

watch(() => [props.messageId, props.status], refresh, { immediate: true })
onBeforeUnmount(() => active?.abort())
defineExpose({ refresh })
</script>

<style scoped>
.faq-capture {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-block: 10px;
  color: #667085;
  font-size: 13px;
}
.faq-capture a {
  color: #2563eb;
}
</style>
