import { createRouter, createWebHistory } from 'vue-router'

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
        path: '/tickets',
        name: 'Tickets',
        component: () => import('@/views/Tickets.vue')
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
