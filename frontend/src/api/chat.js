import { request } from './client'

export async function listConversations({ limit = 20, offset = 0 } = {}) {
  return request(`/conversations?limit=${limit}&offset=${offset}`)
}

export async function getConversation(id) {
  return request(`/conversations/${id}`)
}

export async function deleteConversation(id) {
  return request(`/conversations/${id}`, { method: 'DELETE' })
}

/**
 * 流式提问。
 *
 * ⚠️ 为什么不用 EventSource：
 *     EventSource 只能发 GET，带不了请求体，也带不了
 *     Authorization 头。所以这里用 fetch + ReadableStream，
 *     自己解析 SSE 帧。
 *
 * ⚠️ 为什么必须处理"半个事件"：
 *     网络分片和 SSE 事件边界**没有任何关系** —— 一次 read() 可能
 *     拿到半个 JSON，也可能拿到 3 个半事件。所以要用 buffer 累积，
 *     只处理以 \n\n 结尾的完整帧，剩下的留到下一轮。
 *     这是手写 SSE 解析最容易出错的地方。
 *
 * @param {string} question
 * @param {number|null} conversationId
 * @param {(evt: object) => void} onEvent 每收到一个事件回调一次
 * @param {AbortSignal} signal 用于"停止生成"
 */
export async function askStream(question, conversationId, onEvent, signal) {
  const token = localStorage.getItem('access_token')
  const res = await fetch('/api/v1/chat/stream', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({
      question,
      ...(conversationId ? { conversation_id: conversationId } : {}),
    }),
    signal,
  })

  if (res.status === 401) {
    const err = new Error('登录已失效')
    err.status = 401
    throw err
  }

  // 流开始前的错误仍会用正常状态码返回（提问为空、会话不存在等）
  if (!res.ok) {
    let message = `请求失败 (${res.status})`
    let code
    try {
      const body = await res.json()
      message = body.message || message
      code = body.code
    } catch {
      /* 响应体不是 JSON，用默认消息 */
    }
    const err = new Error(message)
    err.status = res.status
    err.code = code
    throw err
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })

    // 只消费完整帧，最后一段留在 buffer 里等下一轮
    const frames = buffer.split('\n\n')
    buffer = frames.pop() ?? ''
    for (const frame of frames) {
      const line = frame.trim()
      if (!line.startsWith('data:')) continue
      try {
        onEvent(JSON.parse(line.slice(5).trim()))
      } catch {
        // 单帧解析失败不该中断整条流
      }
    }
  }
}
