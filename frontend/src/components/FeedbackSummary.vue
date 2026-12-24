<template>
  <section class="feedback-summary" aria-label="AI 处理反馈汇总">
    <p v-if="failed" role="alert">
      反馈汇总暂时无法读取。
      <el-button link type="primary" @click="load">重试</el-button>
    </p>
    <details v-else-if="summary">
      <summary>
        <strong>AI 处理反馈</strong>
        <span>全时段 · {{ summary.total }} 封</span>
        <span v-for="group in groups" :key="group.key" class="label">
          {{ group.title }} {{ summary.counts[group.key] }}
        </span>
      </summary>
      <p v-if="!summary.total">
        暂无反馈。打开邮件详情，可在原文和回复下方评价 AI 回复或分流结果。
      </p>
      <p v-else>
        每封邮件只计最新一条反馈。已通过其他渠道处理的邮件单独统计。此处不受下方售后日期和类型筛选影响。
      </p>
      <div class="groups">
        <section v-for="group in groups" :key="group.key">
          <h4>{{ group.title }}</h4>
          <dl>
            <div v-for="item in group.labels" :key="item.code">
              <dt>{{ item.label }}</dt>
              <dd>{{ item.count }} 封</dd>
            </div>
          </dl>
        </section>
      </div>
    </details>
    <span v-else role="status">正在读取 AI 处理反馈…</span>
  </section>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import request from '@/utils/request'

const summary = ref(null) // 全时段去重汇总，接口只返回标签和计数。
const failed = ref(false) // 反馈汇总失败时其余售后统计仍然可用。
// 将主要标签按评价对象分组，避免把其他渠道处理的邮件算作负面评价。
const groups = computed(() =>
  Object.entries({ answer: '回复质量', routing: '邮件分流', external: '其他渠道' }).map(
    ([key, title]) => ({
      key, // 后端汇总分组标识。
      title, // 页面显示的分组名称。
      labels: summary.value.labels.filter((item) => item.category === key) // 该分组所有反馈项。
    })
  )
)

// 进入分析页或刷新报表时读取最新反馈分布，接口失败不覆盖主报表。
async function load() {
  failed.value = false
  try {
    summary.value = await request.get('/feedback/summary')
  } catch {
    failed.value = true
  }
}
onMounted(load)
</script>

<style scoped>
.feedback-summary {
  padding: 15px 20px;
  margin-bottom: 18px;
  background: white;
  border-radius: 13px;
  border: 1px solid #dfe6ec;
  color: #4c6177;
  font-size: 13px;
  line-height: 1.6;
}
summary {
  cursor: pointer;
  color: #12695c;
}
summary > * {
  display: inline-block;
  margin: 3px 14px 3px 0;
}
strong {
  font-size: 16px;
  color: #14283c;
}
.label {
  background: #eaf4f1;
  border-radius: 6px;
  padding: 2px 10px;
}
.groups {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 230px), 1fr));
  gap: 18px;
}
.groups section {
  border-top: 1px solid #dfe6ec;
  padding-top: 10px;
}
h4,
dl,
p {
  margin: 0;
}
details p {
  margin: 10px 0;
}
dl > div {
  display: flex;
  justify-content: space-between;
  margin-top: 6px;
}
dd {
  color: #14283c;
  font-weight: 600;
}
</style>
