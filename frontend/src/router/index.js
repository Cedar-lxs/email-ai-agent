import { createRouter, createWebHistory } from 'vue-router'

// 登录页公开访问，工作台页面按路由延迟加载。requiresAuth 控制前端跳转。
const routes = [
  {
    path: '/login',
    name: 'Login',
    component: () => import('@/views/Login.vue'),
    meta: { requiresAuth: false }
  },
  {
    path: '/',
    component: () => import('@/views/Layout.vue'),
    meta: { requiresAuth: true },
    redirect: '/mails',
    // 工作台子页面继承父路由的登录要求，切换页面时共用布局和统计刷新任务。
    children: [
      {
        path: '/mails',
        name: 'MailList',
        component: () => import('@/views/MailList.vue')
      },
      {
        path: '/mails/:id',
        name: 'MailDetail',
        component: () => import('@/views/MailDetail.vue')
      },
      {
        path: '/filters',
        name: 'MailFilters',
        component: () => import('@/views/MailFilters.vue')
      },
      {
        path: '/tickets',
        name: 'Tickets',
        component: () => import('@/views/Tickets.vue')
      },
      {
        path: '/cases',
        name: 'Cases',
        component: () => import('@/views/Cases.vue')
      },
      {
        path: '/analytics',
        name: 'Analytics',
        component: () => import('@/views/Analytics.vue')
      },
      {
        path: '/operations',
        name: 'Operations',
        component: () => import('@/views/Operations.vue')
      },
      {
        path: '/monitoring',
        name: 'Monitoring',
        component: () => import('@/views/Monitoring.vue')
      },
      {
        path: '/knowledge/new',
        name: 'KnowledgeCreate',
        component: () => import('@/views/KnowledgeEditor.vue')
      },
      {
        path: '/knowledge/edit/:filename',
        name: 'KnowledgeEdit',
        component: () => import('@/views/KnowledgeEditor.vue')
      },
      {
        path: '/knowledge',
        name: 'Knowledge',
        component: () => import('@/views/Knowledge.vue')
      },
      {
        path: '/settings',
        name: 'Settings',
        component: () => import('@/views/Settings.vue')
      }
    ]
  }
]

// 使用浏览器历史记录维护页面地址，直接访问子页面时由工作台返回前端入口。
const router = createRouter({
  history: createWebHistory(),
  routes
})

// 本地用户名只用于页面跳转。会话是否有效由后端逐次校验。
router.beforeEach((to, from, next) => {
  const hasSessionMarker = Boolean(localStorage.getItem('username'))

  if (to.meta.requiresAuth && !hasSessionMarker) {
    next('/login')
  } else {
    next()
  }
})

export default router
