import { createApp } from 'vue'
import SupportDashboard from './components/SupportDashboard.vue'

// 单文件打开时没有工作台服务。使用导出时的统计快照，不加载路由或身份验证模块。
const report = JSON.parse(document.getElementById('report-data').textContent)
createApp(SupportDashboard, { report, offline: true }).mount('#app')
