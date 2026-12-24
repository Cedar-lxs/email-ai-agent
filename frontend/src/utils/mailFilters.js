import { reactive } from 'vue'

// 过滤箱统一管理翻页、搜索和写操作，避免旧响应覆盖最新查询。
export function useMailFilters(api) {
  const box = reactive({
    items: [], // 当前页过滤摘要
    total: 0, // 当前条件下的过滤总数
    page: 1, // 页码从 1 开始
    pageSize: 12, // 每页最多显示的邮件数
    query: '', // 主题或发件地址关键词
    rules: [], // 已生效的名单和关键词规则
    loading: false, // 正在更新列表
    saving: false, // 防止并发提交规则及恢复操作
    failed: false // 最新快照获取失败时隐藏旧记录
  })
  let sequence = 0 // 最新请求序号，用于忽略较早返回的过期数据

  // 刷新当前页，最后一项被恢复后回退到仍有数据的最后一页。
  async function refresh(page = box.page) {
    const current = ++sequence
    box.loading = true
    box.failed = false
    try {
      const result = await api.list({ page, page_size: box.pageSize, query: box.query.trim() })
      if (current !== sequence) return
      const lastPage = Math.max(1, Math.ceil(result.total / box.pageSize))
      if (page > lastPage) return refresh(lastPage)
      Object.assign(box, { page, items: result.items, total: result.total, rules: result.rules })
    } catch {
      if (current === sequence) box.failed = true
    } finally {
      if (current === sequence) box.loading = false
    }
  }

  // 一次只执行一个写请求。响应丢失时重新拉取，避免重复提交或误报成功。
  async function commit(action) {
    if (box.saving || box.loading) return false
    box.saving = true
    try {
      await action()
      return true
    } catch {
      // 统一请求层已经显示后端具体原因。
      return false
    } finally {
      await refresh()
      box.saving = false
    }
  }

  return { box, refresh, commit }
}
