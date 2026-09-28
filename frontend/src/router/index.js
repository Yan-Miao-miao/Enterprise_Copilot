import { createRouter, createWebHistory } from 'vue-router'
import { isAuthenticated } from '../api/client'
import Login from '../views/Login.vue'
import Documents from '../views/Documents.vue'
import Chat from '../views/Chat.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/documents' },
    { path: '/login', name: 'login', component: Login },
    { path: '/documents', name: 'documents', component: Documents, meta: { requiresAuth: true } },
    { path: '/chat', name: 'chat', component: Chat, meta: { requiresAuth: true } },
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
})

export default router