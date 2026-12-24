<template>
  <section v-if="summary" class="reply-review" aria-label="回复复核">
    <el-alert
      :type="summary.type"
      :title="summary.title"
      :description="summary.details"
      :closable="false"
      show-icon
    />
    <div v-if="assistance?.references?.length" class="case-links">
      <strong>起草时参考了已获好评的案例，请按当前产品资料确认</strong>
      <router-link
        v-for="(item, index) in assistance.references"
        :key="item.message_id"
        :to="{ name: 'MailDetail', params: { id: item.message_id } }"
        target="_blank"
        rel="noopener noreferrer"
      >
        案例 {{ index + 1 }} · {{ item.topics.join('、') }} · 相关度 {{ item.score }} 分 ↗
      </router-link>
    </div>
    <small v-else-if="assistance?.degraded">起草时案例库不可用，本次未参考历史案例。</small>
  </section>
</template>

<script setup>
import { computed } from 'vue'
import { reviewSummary } from '@/utils/replyReview.js'

const props = defineProps({
  report: Object, // 生成时保留的检查项及与当前正文的比对结果
  assistance: Object, // 仅本地审核可见的历史案例引用
  edited: Boolean // 当前编辑器内容是否不同于加载时的正文
})
// 随编辑器内容即时更新审核标记，切换邮件时不复用上一封的结论。
const summary = computed(() => reviewSummary(props.report, props.edited))
</script>

<style scoped>
.reply-review {
  display: grid;
  gap: 8px;
  margin-bottom: 16px;
}
.case-links {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 18px;
  font-size: 13px;
  line-height: 1.6;
}
.case-links a {
  color: var(--el-color-primary);
}
</style>
