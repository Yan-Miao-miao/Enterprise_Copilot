// 极简用户状态：登录用户信息用响应式保存，页面顶部实时显示。
// 用 Vue 的 reactive + 一个 ref，替换 Vuex/Pinia —— 项目还没复杂到需要它们。

import { reactive } from 'vue'
import { clearTokens, request } from './client'
import { listProjects } from './projects'

export const auth = reactive({
  user: null,
  loading: false,
})

// ---------------------------------------------------------------------------
// 当前项目（多租户隔离的作用域）
// ---------------------------------------------------------------------------
const CURRENT_PROJECT_KEY = 'current_project_id'

export const projects = reactive({
  items: [],
  // 当前选中的项目 id。null 表示"还不知道"，此时接口会落到后端默认项目。
  //
  // ⚠️ 为什么用 localStorage 记住它：用户切到项目 B 后刷新页面，
  //    如果回到默认项目 A，他会以为"资料丢了"。
  currentId: readStoredProjectId(),
  loading: false,
})

function readStoredProjectId() {
  const raw = localStorage.getItem(CURRENT_PROJECT_KEY)
  // ⚠️ 必须转成数字：后端是 int，传字符串 "3" 会被 FastAPI 当 422。
  const n = Number(raw)
  return Number.isInteger(n) && n > 0 ? n : null
}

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
  // 项目状态也要清：否则换个账号登录还会带着上一个账号的项目 id，
  // 而那个 id 属于别人 -> 每个请求都 404，界面上看起来像"系统坏了"。
  projects.items = []
  projects.currentId = null
  localStorage.removeItem(CURRENT_PROJECT_KEY)
}

/**
 * 拉取项目列表，并保证 `currentId` 指向一个**真实存在**的项目。
 *
 * ⚠️ 为什么必须校正 currentId：
 *     localStorage 里记的 id 可能已经失效（项目被删了、或者换了账号）。
 *     不校正的话，之后每个请求都带一个不存在的 project_id -> 全部 404，
 *     而界面只会显示"加载失败"，根本看不出是项目的问题。
 */
export async function loadProjects() {
  projects.loading = true
  try {
    const items = await listProjects()
    projects.items = items
    const exists = items.some((p) => p.id === projects.currentId)
    if (!exists) {
      selectProject(items[0]?.id ?? null)
    }
    return items
  } finally {
    projects.loading = false
  }
}

export function selectProject(id) {
  projects.currentId = id
  if (id == null) {
    localStorage.removeItem(CURRENT_PROJECT_KEY)
  } else {
    localStorage.setItem(CURRENT_PROJECT_KEY, String(id))
  }
}

export function currentProject() {
  return projects.items.find((p) => p.id === projects.currentId) ?? null
}
