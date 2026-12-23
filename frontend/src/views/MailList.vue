<template>
  <div class="mail-list-container">
    <div class="page-header">
      <div>
        <span class="eyebrow">MAIL REVIEW</span>
        <h1>邮件列表</h1>
      </div>
      <el-button type="primary" @click="handleRefresh" :loading="loading">
        <el-icon><Refresh /></el-icon>
        刷新
      </el-button>
    </div>

    <el-card class="stats-card">
      <el-row :gutter="20">
        <el-col :span="6">
          <div class="stat-item">
            <span>待审核</span>
            <strong>{{ stats.draft_ready || 0 }}</strong>
          </div>
        </el-col>
        <el-col :span="6">
          <div class="stat-item">
            <span>已发送</span>
            <strong>{{ stats.replied || 0 }}</strong>
          </div>
        </el-col>
        <el-col :span="6">
          <div class="stat-item">
            <span>转人工</span>
            <strong>{{ stats.escalated || 0 }}</strong>
          </div>
        </el-col>
        <el-col :span="6">
          <div class="stat-item">
            <span>总计</span>
            <strong>{{ stats.total || 0 }}</strong>
          </div>
        </el-col>
      </el-row>
    </el-card>

    <el-card class="mail-card">
      <div class="toolbar">
        <el-input
          v-model="searchQuery"
          placeholder="搜索邮件主题、发件人..."
          :prefix-icon="Search"
          clearable
          @keyup.enter="handleSearch"
          @clear="handleSearch"
          style="width: 300px"
        />

        <el-select v-model="currentStatus" @change="handleSearch" style="width: 150px">
          <el-option label="待审核" value="draft_ready" />
          <el-option label="待确认发送" value="awaiting_confirmation" />
          <el-option label="历史补核" value="historical_review" />
          <el-option label="已发送" value="replied" />
          <el-option label="转人工" value="escalated" />
          <el-option label="已拒绝" value="rejected" />
          <el-option label="全部" value="all" />
        </el-select>
      </div>

      <el-alert
        v-if="currentStatus === 'historical_review'"
        title="这些历史邮件已转人工。请先核对原邮箱的已发送记录，再决定是否需要回复。"
        type="warning"
        :closable="false"
        show-icon
      />
      <el-table
        v-loading="loading"
        :data="mails"
        stripe
        @row-click="handleView"
        style="cursor: pointer"
      >
        <el-table-column type="index" width="50" />

        <el-table-column label="发件人" width="250">
          <template #default="{ row }">
            <div class="sender-info">
              <el-avatar :size="36">{{ senderInitial(row.sender) }}</el-avatar>
              <div>
                <div class="sender-name">{{ senderName(row.sender) }}</div>
                <div class="sender-email">{{ row.sender || '未知发件人' }}</div>
              </div>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="主题" min-width="300">
          <template #default="{ row }">
            <div class="mail-subject">
              <strong>{{ row.subject || '（无主题）' }}</strong>
              <el-tag v-if="row.intent" size="small" type="info" style="margin-left: 8px">
                {{ row.intent }}
              </el-tag>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="状态" width="120">
          <template #default="{ row }">
            <el-tag :type="getStatusType(row.status)">
              {{ getStatusLabel(row.status) }}
            </el-tag>
          </template>
        </el-table-column>

        <el-table-column label="接收时间" width="160">
          <template #default="{ row }">
            {{ formatMailTime(row.received_at) }}
          </template>
        </el-table-column>

        <el-table-column label="操作" width="100" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click.stop="handleView(row)">查看</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination">
        <el-pagination
          v-model:current-page="currentPage"
          :page-size="pageSize"
          :total="total"
          layout="total, prev, pager, next"
          @current-change="loadMails"
        />
      </div>
    </el-card>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { Search, Refresh } from '@element-plus/icons-vue'
import { mailApi } from '@/api/mail'
import { getStatusLabel, getStatusType, formatMailTime } from '@/utils/mailDisplay'

const router = useRouter()

// 加载标记和当前页的邮件明细，切换条件后由最新查询更新。
const loading = ref(false)
const mails = ref([])
// 关键词和处理状态共同限定检索范围，默认展示待审核邮件。
const searchQuery = ref('')
const currentStatus = ref('draft_ready')
// 页码从 1 开始，pageSize 为每页条数，total 为所有匹配项的数量。
const currentPage = ref(1)
const pageSize = ref(20)
const total = ref(0)

// 概览卡片按全邮箱状态计数，total 汇总后端返回的所有状态。
const stats = ref({
  draft_ready: 0,
  replied: 0,
  escalated: 0,
  rejected: 0,
  total: 0
})

// 取地址中 @ 前的部分作为简短显示名，缺失时使用占位名称。
const senderName = (sender) => String(sender || '未知发件人').split('@')[0]
// 用显示名的首字符生成列表头像。
const senderInitial = (sender) => senderName(sender).charAt(0).toUpperCase() || '?'

// 切换筛选条件时，较早发出的请求可能更晚返回。只有最新请求能更新列表。
let requestSequence = 0

// 根据筛选条件和页码读取邮件列表，忽略已失效的响应。
const loadMails = async () => {
  const sequence = ++requestSequence
  loading.value = true
  try {
    const data = await mailApi.getList({
      status: currentStatus.value,
      q: searchQuery.value,
      page: currentPage.value,
      page_size: pageSize.value
    })
    if (sequence !== requestSequence) return
    mails.value = data.mails || []
    total.value = data.total || 0
  } catch (error) {
    console.error('加载邮件列表失败:', error)
  } finally {
    if (sequence === requestSequence) loading.value = false
  }
}

// 统计卡片使用全部邮件的状态计数，分页总数 total 只统计当前筛选结果。
const loadStats = async () => {
  try {
    const data = await mailApi.getStats()
    stats.value = data.counts || {}
    stats.value.total = Object.values(data.counts || {}).reduce((a, b) => a + b, 0)
  } catch (error) {
    console.error('加载统计失败:', error)
  }
}

// 将新筛选条件应用到第一页。
const handleSearch = () => {
  // 筛选条件改变后结果页数可能减少，从首页开始查询，避免停留在空页。
  currentPage.value = 1
  loadMails()
}

// 保留当前筛选条件，同时刷新列表和全局统计。
const handleRefresh = () => {
  loadMails()
  loadStats()
}

// 将邮件标识编码后打开详情，避免标识中的斜线改变路由。
const handleView = (row) => {
  router.push(`/mails/${encodeURIComponent(row.message_id)}`)
}

onMounted(() => {
  loadMails()
  loadStats()
})
</script>

<style scoped>
.mail-list-container {
  max-width: 1600px;
}

.page-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 24px;
}

.eyebrow {
  display: block;
  margin-bottom: 8px;
  color: #2563eb;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.14em;
}

.page-header h1 {
  margin: 0;
  font-size: 28px;
  color: #182230;
}

.stats-card {
  margin-bottom: 20px;
}

.stat-item {
  text-align: center;
  padding: 12px;
}

.stat-item span {
  display: block;
  color: #65758b;
  font-size: 14px;
  margin-bottom: 8px;
}

.stat-item strong {
  display: block;
  font-size: 32px;
  color: #182230;
}

.mail-card {
  box-shadow: 0 12px 36px rgba(20, 33, 55, 0.07);
}

.toolbar {
  display: flex;
  gap: 12px;
  margin-bottom: 16px;
}

.sender-info {
  display: flex;
  align-items: center;
  gap: 12px;
}

.sender-name {
  font-weight: 600;
  color: #182230;
}

.sender-email {
  font-size: 12px;
  color: #65758b;
}

.mail-subject strong {
  color: #182230;
}

.pagination {
  display: flex;
  justify-content: flex-end;
  margin-top: 16px;
}
@media (max-width: 700px) {
  .stats-card :deep(.el-row) {
    row-gap: 12px;
  }
  .stats-card :deep(.el-col) {
    max-width: 50%;
    flex: 0 0 50%;
  }
  .toolbar {
    flex-direction: column;
  }
  .toolbar :deep(.el-input),
  .toolbar :deep(.el-select) {
    width: 100% !important;
  }
  .pagination {
    justify-content: center;
    overflow-x: auto;
  }
  .sender-email {
    max-width: 150px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
}
</style>
