import { request } from './client'

/**
 * 管理接口。
 *
 * ⚠️ 这些接口都要求 admin / superadmin 权限。普通用户调用会拿到 403 ——
 *    前端应当**先判断角色再显示入口**，而不是让用户点了才报错。
 *    但注意：前端隐藏入口只是体验，**真正的拦截在后端**。
 */

export async function listUsers({ limit = 20, offset = 0, keyword = '' } = {}) {
  const params = new URLSearchParams({ limit, offset })
  if (keyword) params.set('keyword', keyword)
  return request(`/admin/users?${params.toString()}`)
}

export async function getStats() {
  return request('/admin/stats')
}

export async function updateUserRole(userId, role) {
  return request(`/admin/users/${userId}/role`, { method: 'PATCH', body: { role } })
}

export async function updateUserActive(userId, isActive) {
  return request(`/admin/users/${userId}/active`, {
    method: 'PATCH',
    body: { is_active: isActive },
  })
}
