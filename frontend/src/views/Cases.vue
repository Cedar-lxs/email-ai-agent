<template>
  <div class="cases-page">
    <header>
      <span class="eyebrow">SUPPORT CASES</span>
      <h1>历史售后案例</h1>
      <p>从已发送的邮件和已解决的人工工单中，查找类似问题及处理方法。</p>
    </header>

    <form class="search-panel" role="search" @submit.prevent="search">
      <div v-if="hasSource" class="source">
        <el-icon><Message /></el-icon>
        <span>按来源邮件检索，可补充型号或故障现象。</span>
        <router-link
          v-if="safeCaseLink(messageId)"
          :to="{ name: 'MailDetail', params: { id: messageId } }"
          target="_blank"
          rel="noopener noreferrer"
        >
          查看来源邮件
        </router-link>
        <button type="button" @click="removeSource">移除来源</button>
      </div>
      <div class="controls">
        <label>
          <span>关键词</span>
          <el-input
            v-model="q"
            size="large"
            :prefix-icon="Search"
            clearable
            maxlength="200"
            :placeholder="
              hasSource ? '可选，补充当前邮件的检索条件' : '输入产品型号、故障现象或配置问题'
            "
            @input="criteria = null"
          />
        </label>
        <label>
          <span>问题类型</span>
          <el-select
            v-model="intent"
            placeholder="全部类型"
            clearable
            size="large"
            @change="search"
          >
            <el-option v-for="item in caseIntents" :key="item" :label="item" :value="item" />
          </el-select>
        </label>
        <label>
          <span>显示上限</span>
          <el-select v-model="limit" size="large" @change="search">
            <el-option
              v-for="size in [5, 10, 20]"
              :key="size"
              :value="size"
              :label="size + ' 条'"
            />
          </el-select>
        </label>
        <el-button
          class="submit"
          native-type="submit"
          type="primary"
          size="large"
          :icon="Search"
          :disabled="!q.trim() && !hasSource"
        >
          检索案例
        </el-button>
      </div>
      <div v-if="!hasSource" class="examples">
        <span>试试这些关键词</span>
        <button v-for="term in examples" :key="term" type="button" @click="useExample(term)">
          {{ term }}
        </button>
      </div>
    </form>

    <SimilarCases v-if="criteria" :params="criteria" />
    <section v-else class="guide">
      <el-icon :size="30"><Reading /></el-icon>
      <h2>先输入问题，再核对环境</h2>
      <p>
        建议同时填写产品型号和具体现象。也可以从邮件详情打开“相似历史案例”，直接用当前邮件检索。
      </p>
    </section>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Message, Reading, Search } from '@element-plus/icons-vue'
import SimilarCases from '@/components/SimilarCases.vue'
import { caseIntents, caseRouteParams, safeCaseLink } from '@/utils/cases'

const route = useRoute()
const router = useRouter()
// 用户正在编辑的检索词、问题类型和最多展示的案例数。
const q = ref('')
const intent = ref('')
const limit = ref(5)
// 已提交的查询快照。输入过程不触发请求，空值表示暂不检索。
const criteria = ref(null)
// 点击后立即用于检索的常见售后问题。
const examples = ['PoE 供电不足', 'VLAN 端口隔离', '光模块不兼容']
// 从路由恢复初始分类和来源邮件标识，兼容旧版链接。
const initial = computed(() => caseRouteParams(route))
const messageId = computed(() => initial.value.message_id)
// 未指定来源时标识为 undefined，解析失败的标识仍需交给查询校验。
const hasSource = computed(() => messageId.value !== undefined)

// 根据来源和关键词提交检索条件，两者都为空时清除结果。
function search() {
  // 关键词只在检索请求中使用，不将用户输入保存到页面地址和浏览记录。
  criteria.value =
    hasSource.value || q.value.trim()
      ? { message_id: messageId.value, q: q.value, intent: intent.value, limit: limit.value }
      : null
}

// 用示例替换当前关键词，并保留问题类型和来源条件。
function useExample(term) {
  q.value = term
  search()
}
// 移除地址中的来源邮件，保留用户输入的检索词。
const removeSource = () => router.replace({ name: 'Cases' })

watch(
  initial,
  (params, previous) => {
    // 移除来源时保留用户已输入的关键词。分析页携带类型时只预选，不进行空检索。
    if (previous?.message_id === undefined || params.message_id !== undefined || params.intent) {
      q.value = ''
      intent.value = params.intent
      limit.value = 5
    }
    search()
  },
  { immediate: true }
)
</script>

<style scoped>
.cases-page {
  --accent: #14715c;
  --el-color-primary: var(--accent);
  --el-color-primary-light-3: #398c77;
  --el-color-primary-dark-2: #115945;
  --el-color-primary-light-9: #eaf6f1;
  max-width: 1400px;
  color: #192b31;
}
.eyebrow {
  color: var(--accent);
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.14em;
}
h1 {
  margin: 5px 0 8px;
  font-size: 28px;
}
p,
.examples,
.source {
  color: #607179;
  font-size: 14px;
  line-height: 1.75;
}
.search-panel {
  margin: 22px 0;
  padding: 22px 24px;
  border-radius: 12px;
  border: 1px solid #dce6e2;
  background: #fff;
  box-shadow: 0 2px 6px #102b2210;
}
.controls {
  display: grid;
  grid-template-columns: minmax(220px, 1fr) minmax(140px, 200px) 104px auto;
  align-items: end;
  gap: 14px;
}
label {
  min-width: 0;
}
label > span {
  display: block;
  font-size: 13px;
  color: #41535b;
  font-weight: 600;
  margin-bottom: 7px;
}
.source,
.examples {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
  font-size: 13px;
}
.source {
  margin-bottom: 18px;
  background: #eff8f5;
  padding: 10px 14px;
  border-radius: 7px;
}
.source button {
  margin-left: auto;
}
.examples {
  margin-top: 16px;
}
.source button,
.examples button,
a {
  font: inherit;
  color: var(--accent);
  cursor: pointer;
}
.source button,
.examples button {
  border: 0;
  background: none;
}
.examples button {
  padding: 3px 10px;
  border-radius: 6px;
  background: #f0f6f4;
}
.examples button:hover {
  background: #e1efea;
}
button:hover:not(.el-button) {
  text-decoration: underline;
}
.submit {
  font-size: 14px;
  color: #fff;
  font-weight: 600;
}
.guide {
  text-align: center;
  padding: 58px 16px;
  color: var(--accent);
}
.guide h2 {
  font-size: 17px;
  color: #263f43;
  margin: 12px 0 8px;
}
.guide p {
  max-width: 460px;
  margin: auto;
}
@media (max-width: 1090px) {
  .controls {
    grid-template-columns: minmax(0, 1fr) 100px auto;
  }
  .controls label:first-child {
    grid-column: 1/-1;
  }
}
@media (max-width: 560px) {
  .controls {
    grid-template-columns: minmax(0, 1fr) 105px;
  }
  .submit {
    grid-column: 1/-1;
  }
  .examples span {
    width: 100%;
  }
  .search-panel {
    padding: 16px;
  }
}
</style>
