import { request, setTokens } from './client'

export async function login(username, password) {
  const data = await request('/auth/login', {
    method: 'POST',
    auth: false,
    body: { username, password },
  })
  setTokens(data) // 把 access/refresh 写进 localStorage
  return data
}

export async function register(username, password, email = null) {
  return request('/auth/register', {
    method: 'POST',
    auth: false,
    body: { username, password, email },
  })
}

export async function fetchMe() {
  return request('/auth/me')
}