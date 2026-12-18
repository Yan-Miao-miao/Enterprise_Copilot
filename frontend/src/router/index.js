import { createRouter, createWebHistory } from 'vue-router'
import { isAuthenticated } from '../api/client'
import Login from '../views/Login.vue'
import Documents from '../views/Documents.vue'
import Chat from '../views/Chat.vue'
import Projects from '../views/Projects.vue'
import Admin from '../views/Admin.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/documents' },
    { path: '/login', name: 'login', component: Login },
    { path: '/documents', name: 'documents', component: Documents, meta: { requiresAuth: true } },
    { path: '/chat', name: 'chat', component: Chat, meta: { requiresAuth: true } },
    { path: '/projects', name: 'projects', component: Projects, meta: { requiresAuth: true } },
    // ⚠️ 这里的 meta.adminOnly 只是**体验层**的拦截：
    //    真正的权限判断在后端（require_role）。前端隐藏入口不代表安全，
    //    但可以让普通用户不去点一个必然 403 的页面。
    { path: '/admin', name: 'admin', component: Admin, meta: { requiresAuth: true, adminOnly: true } },
    { path: '/:pathMatch(.*)*', redirect: '/documents' },
  ],
})

router.beforeEach((to) => {
  if (to.meta.requiresAuth && !isAuthenticated()) {
    return { path: '/login', query: { redirect: to.fullPath } }
  }
  if (to.path === '/login' && isAuthenticated()) {
    return '/documents'
  }
  // 管理页的角色检查放在路由守卫里做不了（此时还没拉 /auth/me）。
  // 所以交给页面自己：Admin.vue 拉接口拿到 403 时会显示"权限不足"。
  // 这里**不拦**，避免刷新页面时因为 user 还没加载而把管理员挡在外面。
})

export default router