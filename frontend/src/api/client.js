// 极简 HTTP 客户端：封装 fetch + 自动携带 token + 401 时自动刷新重试。
// 后端统一返回 { code, message }，这里把两种错误归一成 ApiError。

const BASE = '/api/v1'

export class ApiError extends Error {
  constructor(status, code, message) {
    super(message || '请求失败')
    this.status = status
    this.code = code
  }
}

let refreshPromise = null

function getToken() {
  return localStorage.getItem('access_token')
}

function setTokens({ access_token, refresh_token }) {
  if (access_token) localStorage.setItem('access_token', access_token)
  if (refresh_token) localStorage.setItem('refresh_token', refresh_token)
}

export function clearTokens() {
  localStorage.removeItem('access_token')
  localStorage.removeItem('refresh_token')
}

export function isAuthenticated() {
  return Boolean(localStorage.getItem('access_token'))
}

// 用 refresh_token 换新 access token。并发只会发一次请求。
function tryRefresh() {
  const refresh = localStorage.getItem('refresh_token')
  if (!refresh) return Promise.resolve(false)
  refreshPromise ??= fetch(`${BASE}/auth/refresh`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ refresh_token: refresh }),
  })
    .then(async (res) => {
      if (!res.ok) return false
      const data = await res.json()
      localStorage.setItem('access_token', data.access_token) // refresh 不换发 refresh_token
      return true
    })
    .catch(() => false)
    .finally(() => {
      refreshPromise = null
    })
  return refreshPromise
}

async function doFetch(path, { method = 'GET', headers = {}, body, signal } = {}, token) {
  const h = { ...headers }
  if (token) h['Authorization'] = `Bearer ${token}`
  if (body !== undefined && !(body instanceof FormData)) h['Content-Type'] = 'application/json'
  const payload =
    body === undefined
      ? undefined
      : body instanceof FormData
        ? body
        : JSON.stringify(body)
  // signal 用于"停止"：agent 模式是非流式的，一次请求可能等好几秒，
  // 没有它就没办法中途取消。
  return fetch(BASE + path, { method, headers: h, body: payload, signal })
}

async function parseResponse(res) {
  if (res.status === 204) return undefined
  const text = await res.text()
  if (!text) return undefined
  try {
    return JSON.parse(text)
  } catch {
    return text
  }
}

export async function request(path, options = {}) {
  const { auth = true, ...opts } = options

  let res = await doFetch(path, opts, auth ? getToken() : null)

  // 401：尝试刷新一次后重试；失败则登录态不可恢复，清 token 并跳登录
  if (res.status === 401 && auth) {
    const refreshed = await tryRefresh()
    if (refreshed) {
      res = await doFetch(path, opts, getToken())
    } else {
      clearTokens()
      if (window.location.pathname !== '/login') {
        window.location.assign('/login')
      }
    }
  }

  const data = await parseResponse(res)
  if (res.status >= 400) {
    throw new ApiError(res.status, data?.code, data?.message)
  }
  return data
}

export { setTokens }