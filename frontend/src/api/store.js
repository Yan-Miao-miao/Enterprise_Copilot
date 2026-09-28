// 极简用户状态：登录用户信息用响应式保存，页面顶部实时显示。
// 用 Vue 的 reactive + 一个 ref，替换 Vuex/Pinia —— 项目还没复杂到需要它们。

import { reactive } from 'vue'
import { clearTokens, request } from './client'

export const auth = reactive({
  user: null,
  loading: false,
})

export function setUser(user) {
  auth.user = user
}

export async function loadMe() {
  auth.loading = true
  try {
    auth.user = await request('/auth/me')
  } catch {
    auth.user = null
  } finally {
    auth.loading = false
  }
}

export function logout() {
  clearTokens()
  auth.user = null
}