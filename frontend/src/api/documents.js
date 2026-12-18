import { request } from './client'
import { projects } from './store'

/**
 * 项目作用域参数。
 *
 * ⚠️ 为什么统一在这里拼：四个接口都要带，散落各处必然有一处漏掉 ——
 *    漏掉的那一个会静默落到"默认项目"，表现为"切了项目还在看老资料"，
 *    而且不报错。（后端把 project_id 设成必填是为了防"忘过滤"，
 *    但接口层允许省略、落到默认项目，所以前端漏拼是**不会报错**的。）
 */
function scope() {
  return projects.currentId != null ? `project_id=${projects.currentId}` : ''
}

function withScope(path, sep) {
  const s = scope()
  if (!s) return path
  return `${path}${sep}${s}`
}

export async function listDocuments({ limit = 100, offset = 0 } = {}) {
  return request(withScope(`/documents?limit=${limit}&offset=${offset}`, '&'))
}

export async function uploadDocument(file) {
  const form = new FormData()
  form.append('file', file)
  return request(withScope('/documents', '?'), { method: 'POST', body: form })
}

export async function getDocument(id) {
  return request(`/documents/${id}`)
}

export async function deleteDocument(id) {
  return request(`/documents/${id}`, { method: 'DELETE' })
}

export async function retryDocument(id) {
  return request(`/documents/${id}/retry`, { method: 'POST' })
}
