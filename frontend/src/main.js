import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import 'element-plus/dist/index.css'
import App from './App.vue'
import router from './router'

// 在线工作台入口，独立导出的分析报表由 report-entry.js 启动。
const app = createApp(App)
// 供各工作台页面共享登录状态。
const pinia = createPinia()

app.use(pinia)
app.use(router)
app.use(ElementPlus)

app.mount('#app')
