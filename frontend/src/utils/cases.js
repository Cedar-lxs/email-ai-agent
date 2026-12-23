import { reactive } from 'vue'

// 案例页、统计页共用的检索类型，路由传入的类型也必须在此范围内。
export const caseIntents = [
  '技术参数咨询',
  '安装配置',
  '使用指导',
  '故障排查',
  '网络连接',
  '软件固件',
  '兼容性问题',
  '其他技术问题',
  '业务问题',
  '其他',
  '未分类'
]

// 拒绝控制字符和未配对的 UTF-16 代理项，确保检索参数能往返编码。
const invalidText = /[\u0000-\u001f\u007f-\u009f\ud800-\udfff]/u
// 来源邮件标识在地址片段中的固定前缀。
const sourcePrefix = '#message_id='
// 把旧分类名称映射到检索接口使用的标准名称。
const normalizeIntent = (value) => (value === '故障' ? '故障排查' : value)

// 地址片段不会随页面请求发送给服务器。用 Base64URL 保留 ID 内原有的百分号，
// 避免路由二次解码。编码后的地址仍能还原原始标识，不用它传递密钥。
export function caseLocation(id) {
  const bytes = new TextEncoder().encode(id)
  const encoded = btoa(String.fromCharCode(...bytes))
    .replaceAll('+', '-')
    .replaceAll('/', '_')
    .replace(/=+$/, '')
  return { name: 'Cases', hash: sourcePrefix + encoded }
}

// 解码来源邮件标识，编码或 UTF-8 内容无效时返回 null，交由参数校验处理。
function sourceFromHash(hash) {
  const encoded = hash.slice(sourcePrefix.length)
  if (!/^[A-Za-z0-9_-]{1,16384}$/.test(encoded)) return null
  try {
    const binary = atob(encoded.replaceAll('-', '+').replaceAll('_', '/'))
    const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0))
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes)
  } catch {
    return null
  }
}

// 优先从地址片段恢复来源，兼容旧链接的查询参数，并过滤未知分类。
export function caseRouteParams({ hash = '', query = {} }) {
  const intent = normalizeIntent(query.intent)
  return {
    message_id: hash.startsWith(sourcePrefix) ? sourceFromHash(hash) : query.message_id,
    intent: caseIntents.includes(intent) ? intent : ''
  }
}

// 可以查询的 ID 不一定适合作为路径。拦住协议、路径回退、编码的分隔符及多重编码。
export function safeCaseLink(id) {
  return (
    typeof id === 'string' &&
    !!id.trim() &&
    id.length <= 4096 &&
    id === id.trim() &&
    !invalidText.test(id) &&
    !/^(?:[a-z][\w+.-]*:|\/)|\\|(?:^|\/)\.{1,2}(?:\/|$)|%(?:25)*(?:2e|2f|5c|00|0a|0d)/i.test(id)
  )
}

// 校验并整理请求，只传有值的筛选项。来源邮件与关键词至少需要一项。
export function caseParams({ q = '', message_id = '', intent = '', limit = 5 }) {
  if (typeof message_id !== 'string' || invalidText.test(message_id) || message_id.length > 4096)
    throw new Error('来源邮件标识无效，请移除来源后用关键词检索。')
  if (typeof q !== 'string' || q.trim().length > 200 || invalidText.test(q))
    throw new Error('请使用 200 字以内的单行关键词。')
  if (!q.trim() && !message_id.trim()) throw new Error('请输入检索关键词或选择来源邮件。')
  if (!Number.isInteger(limit) || limit < 1 || limit > 20) throw new Error('最多可查看 20 条案例。')
  const params = { limit }
  if (q.trim()) params.q = q.trim()
  if (message_id.trim()) params.message_id = message_id
  if (intent) {
    const category = normalizeIntent(intent)
    if (!caseIntents.includes(category)) throw new Error('请选择有效的问题类型。')
    params.intent = category
  }
  return params
}

// 为每个案例面板独立维护查询状态，防止不同面板相互覆盖。
export function useCaseSearch(api) {
  // data 保存本次查询响应，error 保存可显示给用户的校验或请求错误。
  const state = reactive({ loading: false, data: null, error: '' })
  // 每次重置递增序号，只有最新一轮查询可以更新面板。
  let sequence = 0
  // 清空结果和错误，同时让仍在途的请求失效。
  function reset() {
    sequence++
    state.loading = false
    state.error = ''
    state.data = null
  }

  // 校验查询条件后检索案例，仅接收包含案例列表的响应。
  async function run(criteria) {
    reset()
    const current = sequence
    let params
    try {
      params = caseParams(criteria)
    } catch (error) {
      state.error = error.message
      return
    }
    state.loading = true
    try {
      const data = await api.search(params)
      // 切换源邮件、修改条件或清空查询后，旧请求的结果和错误都作废。
      if (current !== sequence) return
      if (!Array.isArray(data?.cases)) throw new Error('案例数据格式异常')
      state.data = data
    } catch (error) {
      if (current !== sequence) return
      state.error =
        error.response?.status === 404
          ? '未找到来源邮件，请核对邮件状态或改用关键词检索。'
          : '暂时无法检索历史案例，请重试。'
    } finally {
      if (current === sequence) state.loading = false
    }
  }
  return { state, run, reset }
}
