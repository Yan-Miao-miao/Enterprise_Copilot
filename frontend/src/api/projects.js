import { request } from './client'

/**
 * 项目（多租户隔离的单位）。
 *
 * 每个用户登录后自动有一个「我的项目」（后端注册时建的）。
 * 用户可以再建更多，每个项目里的资料和对话**互不可见**。
 */

export async function listProjects({ limit = 100, offset = 0 } = {}) {
  return request(`/projects?limit=${limit}&offset=${offset}`)
}

export async function createProject(name) {
  return request('/projects', { method: 'POST', body: { name } })
}

export async function renameProject(id, name) {
  return request(`/projects/${id}`, { method: 'PATCH', body: { name } })
}

/**
 * 删除项目 —— **会连带删掉里面的全部资料和对话**，不可恢复。
 * 调用方必须先二次确认。
 */
export async function deleteProject(id) {
  return request(`/projects/${id}`, { method: 'DELETE' })
}
