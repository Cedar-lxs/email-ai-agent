import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { authApi } from '@/api/auth'

// 集中维护用户名显示与会话操作，登录状态以服务端校验结果为准。
export const useAuthStore = defineStore('auth', () => {
  // 跨刷新保留的用户名，退出或校验失败时清除。
  const username = ref(localStorage.getItem('username') || '')

  // 仅指本地存在登录标记，不能作为服务端接口的授权依据。
  const isAuthenticated = computed(() => !!username.value)

  // 本地只保留用户名供页面恢复显示，登录凭据由浏览器通过 HttpOnly Cookie 携带。
  const rememberUser = (value) => {
    username.value = value || ''
    if (username.value) localStorage.setItem('username', username.value)
    else localStorage.removeItem('username')
  }

  // 读取初始化和登录状态，并同步当前用户名。
  const status = async () => {
    const data = await authApi.status()
    rememberUser(data.authenticated ? data.username : '')
    return data
  }

  // 首次创建管理员后使用服务端返回的用户名更新本地状态。
  const setup = async (loginUsername, password, confirmPassword) => {
    const data = await authApi.setup(loginUsername, password, confirmPassword)
    rememberUser(data.username)
    return data
  }

  // 登录成功后记住用户名，返回服务端会话信息供页面使用。
  const login = async (loginUsername, password) => {
    const data = await authApi.login(loginUsername, password)
    rememberUser(data.username)
    return data
  }

  // 退出请求失败时仍清除本地用户名，服务端会话是否撤销取决于请求结果。
  const logout = async () => {
    try {
      await authApi.logout()
    } finally {
      rememberUser('')
    }
  }

  // 仅清理浏览器中的登录标记，不向服务端发出注销请求。
  const clearSession = () => rememberUser('')

  // 主动验证当前会话，失败时清除本地用户名并返回 false。
  const checkAuth = async () => {
    try {
      const data = await authApi.verify()
      rememberUser(data.username)
      return true
    } catch (error) {
      rememberUser('')
      return false
    }
  }

  return {
    username,
    isAuthenticated,
    status,
    setup,
    login,
    logout,
    clearSession,
    checkAuth
  }
})
