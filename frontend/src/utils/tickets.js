import { computed, reactive } from 'vue'

// 按工单当前状态控制可选动作，提交时由服务端再次核对。
const allowedActions = {
  unassigned: ['claim', 'assign', 'note'],
  in_progress: ['wait', 'assign', 'resolve', 'note'],
  waiting_customer: ['resume', 'assign', 'resolve', 'note'],
  resolved: ['reopen', 'note']
}

// 未知状态不提供操作入口，避免误改工单。
export const ticketActions = (status) =>
  Object.hasOwn(allowedActions, status) ? allowedActions[status] : []
// 结案、重新打开和单独补充备注时必须写明原因或内容。
export const requiresNote = (action) => ['resolve', 'reopen', 'note'].includes(action)

// 独立管理工单队列的筛选条件、分页和异步加载结果。
export function useTicketList(api) {
  // 默认查看未结案工单，query 为检索词，assignee 为负责人筛选值。
  const queue = reactive({
    status: 'open',
    query: '',
    assignee: '',
    // 页码从 1 开始，pageSize 表示每页工单数。
    page: 1,
    pageSize: 20,
    // tickets 只含当前页，counts 为各状态数量，total 用于当前查询的分页。
    tickets: [],
    counts: {},
    total: 0,
    // 列表独立维护请求进度和可展示的失败原因。
    loading: false,
    error: ''
  })
  // 每次加载递增序号，只允许最新请求更新队列。
  let sequence = 0

  // 查询可能交错完成，过期结果不能覆盖当前筛选或移除加载状态。
  async function loadPage(page = queue.page) {
    const current = ++sequence
    queue.page = page
    queue.loading = true
    queue.error = ''
    try {
      const data = await api.list({
        status: queue.status,
        query: queue.query.trim(),
        assignee: queue.assignee.trim(),
        page,
        page_size: queue.pageSize
      })
      if (current !== sequence) return
      const lastPage = Math.max(1, Math.ceil(data.total / queue.pageSize))
      if (page > lastPage) return loadPage(lastPage)
      queue.tickets = data.tickets
      queue.counts = data.counts
      queue.total = data.total
    } catch (error) {
      if (current !== sequence) return
      queue.error = error.response?.data?.error || '工单列表加载失败，请刷新重试。'
      queue.tickets = []
      queue.total = 0
      queue.counts = {}
    } finally {
      if (current === sequence) queue.loading = false
    }
  }
  return { queue, loadPage }
}

// 新建一份空操作表单，切换工单时清除上一个操作的负责人和备注。
const blankForm = () => ({ action: '', assignee: '', note: '' })

// 管理单张工单的详情和编辑状态，防止晚到的响应覆盖新选择。
export function useTicketEditor(api) {
  const editor = reactive({
    // 当前工单及读取时的版本号，与尚未提交的操作表单分开保留。
    ticket: null,
    ...blankForm(),
    // 分别记录读取和提交流程，操作失败时展示对应错误。
    loading: false,
    saving: false,
    error: '',
    // 版本过期或写入结果无法确定时，必须重新读取详情才能继续提交。
    stale: false
  })
  // 每次打开工单递增序号，忽略已离开工单的读取和保存结果。
  let sequence = 0

  // 切换工单时重置表单，重新读取同一工单时保留尚未提交的备注。
  async function loadDetail(id) {
    const current = ++sequence
    const sameTicket = !!id && editor.ticket?.message_id === id
    if (!sameTicket) Object.assign(editor, blankForm(), { ticket: null })
    editor.action = ''
    editor.saving = false
    editor.loading = !!id
    editor.error = ''
    editor.stale = false
    if (!id) return
    try {
      const detail = await api.detail(id)
      if (detail?.message_id !== id) throw new Error('工单编号不符')
      if (current === sequence) editor.ticket = detail
    } catch (error) {
      if (current !== sequence) return
      editor.error = error.response?.data?.error || '工单加载失败，请重新读取。'
      editor.stale = true
    } finally {
      if (current === sequence) editor.loading = false
    }
  }

  // 同时检查工单版本、状态允许的动作、备注和新负责人是否有效。
  const canSubmit = computed(() => {
    const { ticket, action, note, assignee, loading, saving, stale } = editor
    if (!ticket || loading || saving || stale || !ticketActions(ticket.status).includes(action))
      return false
    if (!Number.isInteger(ticket.version) || ticket.version < 0) return false
    if (note.length > 1000 || (requiresNote(action) && !note.trim())) return false
    return (
      action !== 'assign' ||
      (assignee.trim() !== '' && assignee.trim() !== ticket.assignee && assignee.length <= 64)
    )
  })

  // 提交当前动作，只有响应仍对应打开的工单且保存成功时才返回 true。
  async function submit() {
    if (!canSubmit.value) return false
    const current = sequence
    const { ticket, action, note, assignee } = editor
    // 操作人由后端会话确定。只提交当前动作需要的内容与读取时的版本。
    const data = { action, version: ticket.version }
    if (note.trim()) data.note = note.trim()
    if (action === 'assign') data.assignee = assignee.trim()
    editor.saving = true
    editor.error = ''
    try {
      const updated = await api.update(ticket.message_id, data)
      if (updated?.message_id !== ticket.message_id) throw new Error('工单编号不符')
      if (current !== sequence) return false
      editor.ticket = updated
      Object.assign(editor, blankForm())
      return true
    } catch (error) {
      if (current !== sequence) return false
      const status = error.response?.status
      // 请求超时也可能已写入。保留本地备注，先核对处理记录，再决定是否继续。
      editor.stale = !status || status === 409 || status === 404 || status >= 500
      editor.error = editor.stale
        ? '请重新读取工单，核对最新处理记录后再选择操作。已填写的备注会保留。'
        : error.response?.data?.error || '工单更新失败，请检查填写内容。'
      return false
    } finally {
      if (current === sequence) editor.saving = false
    }
  }
  return { editor, loadDetail, canSubmit, submit }
}
