import axios from 'axios'
import { ElMessage } from 'element-plus'
import router from '@/router'

// 工作台统一使用同源 API 和会话 Cookie。默认超时按毫秒设置，可由单个请求覆盖。
const request = axios.create({
  baseURL: '/api',
  timeout: 30000,
  withCredentials: true
})

// 读取浏览器允许脚本访问的指定 Cookie，缺失时返回空串。
const readCookie = (name) => {
  const prefix = `${name}=`
  const item = document.cookie.split('; ').find((value) => value.startsWith(prefix))
  return item ? decodeURIComponent(item.slice(prefix.length)) : ''
}

// 对每次请求读取最新的令牌，避免会话切换后复用旧值。
request.interceptors.request.use(
  (config) => {
    const method = (config.method || 'get').toLowerCase()
    // 写操作需同时携带会话 Cookie 和与当前会话配对的 CSRF 令牌。
    if (!['get', 'head', 'options'].includes(method)) {
      const csrfToken = readCookie('email_agent_csrf')
      if (csrfToken) config.headers['X-CSRF-Token'] = csrfToken
    }
    return config
  },
  (error) => {
    return Promise.reject(error)
  }
)

// 页面直接使用 JSON 响应体。统一提示错误后仍将失败传给调用方。
request.interceptors.response.use(
  (response) => {
    // 代理配置错误时，接口可能返回状态码为 200 的 HTML 首页。先校验类型再交给页面。
    const contentType = response.headers?.['content-type'] || ''
    if (!contentType.includes('application/json')) {
      ElMessage.error('后端接口版本不匹配，请重启后端服务后刷新页面')
      return Promise.reject(new Error('API 返回了非 JSON 响应'))
    }
    return response.data
  },
  (error) => {
    // 离开详情页会主动停止进度查询，避免将主动取消提示为网络故障。
    if (axios.isCancel(error)) return Promise.reject(error)
    if (error.response) {
      const { status, data } = error.response

      // 登录或改密时，401 也可能表示密码错误。保留当前表单，避免误跳转到登录页。
      const publicAuthRequest = ['/auth/login', '/auth/setup', '/auth/password'].some((path) =>
        error.config?.url?.includes(path)
      )
      if (status === 401 && !publicAuthRequest) {
        localStorage.removeItem('username')

        if (router.currentRoute.value.path !== '/login') {
          router.replace({ path: '/login', query: { reason: 'expired' } })
          ElMessage.error(data?.error || '登录已过期，请重新登录')
        }
      } else if (status === 401) {
        ElMessage.error(data?.error || '用户名或密码错误')
      } else if (status === 403) {
        ElMessage.error('没有权限访问')
      } else {
        ElMessage.error(data?.error || data?.message || '请求失败')
      }
    } else {
      ElMessage.error(error.message || '网络错误，请确认后端服务已启动')
    }

    return Promise.reject(error)
  }
)

export default request
