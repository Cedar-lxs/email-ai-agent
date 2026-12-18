import { computed, reactive } from 'vue'

const allowedActions = {
  unassigned: ['claim', 'assign', 'note'],
  in_progress: ['wait', 'assign', 'resolve', 'note'],
  waiting_customer: ['resume', 'assign', 'resolve', 'note'],
  resolved: ['reopen', 'note']
}

export const ticketActions = (status) =>
  Object.hasOwn(allowedActions, status) ? allowedActions[status] : []
export const requiresNote = (action) => ['resolve', 'reopen', 'note'].includes(action)

export function useTicketList(api) {
  const queue = reactive({
    status: 'open',
    query: '',
    assignee: '',
    page: 1,
    pageSize: 20,
    tickets: [],
    counts: {},
    total: 0,
    loading: false,
    error: ''
  })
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

const blankForm = () => ({ action: '', assignee: '', note: '' })

export function useTicketEditor(api) {
  const editor = reactive({
    ticket: null,
    ...blankForm(),
    loading: false,
    saving: false,
    error: '',
    stale: false
  })
  let sequence = 0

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
