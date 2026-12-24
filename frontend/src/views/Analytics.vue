<template>
  <div class="analytics-workspace">
    <FeedbackSummary v-if="report" :key="report.generated_at" />
    <el-alert v-if="loadError" type="error" :closable="false" :title="loadError" show-icon>
      <el-button :loading="busy" link @click="refresh">重试</el-button>
    </el-alert>
    <SupportDashboard v-if="report" :report="report" :busy="busy" @refresh="refresh" />
    <el-skeleton v-else-if="busy" :rows="10" animated />
  </div>
</template>

<script setup>
import { onMounted, ref, shallowRef } from 'vue'
import request from '@/utils/request'
import FeedbackSummary from '../components/FeedbackSummary.vue'
import SupportDashboard from '../components/SupportDashboard.vue'

// 保留最近一次成功加载的整份统计快照，刷新时整体替换。
const report = shallowRef(null)
// busy 阻止并发刷新，loadError 区分首次加载失败和更新失败。
const busy = ref(false)
const loadError = ref('')
// 从工作台获取最新售后统计，失败时仍可查看上次数据。
async function refresh() {
  if (busy.value) return
  busy.value = true
  loadError.value = ''
  try {
    report.value = await request.get('/support/analytics')
  } catch {
    loadError.value = report.value ? '刷新失败，保留上次统计。' : '售后分析暂时无法加载。'
  } finally {
    busy.value = false
  }
}
onMounted(refresh)
</script>
