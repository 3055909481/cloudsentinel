import { createRouter, createWebHashHistory } from 'vue-router'
import { getToken } from './api'
import Dashboard from './views/Dashboard.vue'
import Tasks from './views/Tasks.vue'
import Machines from './views/Machines.vue'
import Breaker from './views/Breaker.vue'
import Accounts from './views/Accounts.vue'
import Notify from './views/Notify.vue'
import Events from './views/Events.vue'
import Settings from './views/Settings.vue'
import Login from './views/Login.vue'

const routes = [
  { path: '/login', component: Login, meta: { public: true, title: '登录' } },
  { path: '/', component: Dashboard, meta: { title: '概览仪表盘', icon: 'grid' } },
  { path: '/tasks', component: Tasks, meta: { title: '抢机任务', icon: 'tasks' } },
  { path: '/machines', component: Machines, meta: { title: '我的机器', icon: 'server' } },
  { path: '/breaker', component: Breaker, meta: { title: '预算与熔断', icon: 'shield' } },
  { path: '/accounts', component: Accounts, meta: { title: '账号与密钥', icon: 'key' } },
  { path: '/notify', component: Notify, meta: { title: '通知中心', icon: 'bell' } },
  { path: '/events', component: Events, meta: { title: '事件日志', icon: 'list' } },
  { path: '/settings', component: Settings, meta: { title: '设置', icon: 'gear' } },
]

const router = createRouter({
  history: createWebHashHistory(),
  routes,
})

router.beforeEach((to, from, next) => {
  if (to.meta.public) {
    next()
  } else if (!getToken()) {
    next({ path: '/login', query: { redirect: to.fullPath } })
  } else {
    next()
  }
})

export default router

export function menuItems() {
  return routes.filter(r => r.meta && r.meta.title && !r.meta.public)
}
