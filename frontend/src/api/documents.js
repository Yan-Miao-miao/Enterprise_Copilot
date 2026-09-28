import { request } from './client'

export async function listDocuments({ limit = 100, offset = 0 } = {}) {
  return request(`/documents?limit=${limit}&offset=${offset}`)
}

export async function uploadDocument(file) {
  const form = new FormData()
  form.append('file', file)
  return request('/documents', { method: 'POST', body: form })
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