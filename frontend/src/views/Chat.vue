<template>
  <AppShell>
    <div class="chat-layout">
      <!-- 会话列表 -->
      <aside class="sidebar card">
        <div class="sidebar-head">
          <strong>会话</strong>
          <button class="btn btn-ghost btn-sm" title="新会话" @click="newConversation">
            ＋
          </button>
        </div>

        <div v-if="!conversations.length" class="sidebar-empty muted">
          还没有会话
        </div>

        <div
          v-for="c in conversations"
          :key="c.id"
          :class="['conv-item', c.id === conversationId && 'active']"
          @click="openConversation(c.id)"
        >
          <span class="conv-title" :title="c.title">{{ c.title || '新会话' }}</span>
          <button class="conv-del" title="删除" @click.stop="removeConversation(c)">
            ×
          </button>
        </div>
      </aside>

      <!-- 对话区 -->
      <section class="chat-main">
        <div ref="scrollBox" class="messages">
          <div v-if="!messages.length && !streaming" class="empty-state">
            <div class="icon">💬</div>
            <p>基于文档库的智能问答</p>
            <p class="muted">先在「文档库」上传资料，再向它提问</p>
          </div>

          <div v-for="(m, i) in messages" :key="i" :class="['msg', m.role]">
            <div class="avatar">{{ m.role === 'user' ? '我' : 'AI' }}</div>
            <div class="bubble-wrap">
              <div class="bubble">
                <span class="text">{{ m.content }}</span
                ><span v-if="m.streaming" class="caret"></span>
              </div>

              <div v-if="m.refused" class="refused-hint">
                知识库里没有找到相关资料。可以换个说法，或先上传相关文档。
              </div>

              <div v-if="m.sources && m.sources.length" class="sources">
                <div class="sources-head" @click="m.showSources = !m.showSources">
                  引用来源 {{ m.sources.length }} 条
                  <span class="chev">{{ m.showSources ? '▾' : '▸' }}</span>
                </div>
                <div v-if="m.showSources" class="source-list">
                  <div v-for="(s, j) in m.sources" :key="j" class="source">
                    <div class="source-head">
                      [{{ j + 1 }}] {{ s.filename }} #{{ s.chunk_index }}
                      <span class="muted">score {{ s.score.toFixed(4) }}</span>
                    </div>
                    <div class="source-text">{{ s.text }}</div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div v-if="error" class="alert error chat-error">{{ error }}</div>

        <div class="composer">
          <textarea
            v-model="draft"
            class="input"
            rows="2"
            placeholder="问点什么…（Enter 发送，Shift+Enter 换行）"
            :disabled="streaming"
            @keydown.enter.exact.prevent="send"
          ></textarea>
          <button v-if="!streaming" class="btn btn-primary" :disabled="!draft.trim()"
                  @click="send">
            发送
          </button>
          <button v-else class="btn" @click="stop">停止</button>
        </div>
      </section>
    </div>
  </AppShell>
</template>

<script setup>
import { ref, nextTick, onMounted } from 'vue'
import AppShell from '../components/AppShell.vue'
import {
  askStream, deleteConversation, getConversation, listConversations,
} from '../api/chat'

const REFUSAL = '根据现有资料无法回答'

const conversations = ref([])
const conversationId = ref(null)
const messages = ref([])
const draft = ref('')
const streaming = ref(false)
const error = ref('')
const scrollBox = ref(null)

let controller = null

function scrollToBottom() {
  nextTick(() => {
    const el = scrollBox.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

async function refreshConversations() {
  try {
    conversations.value = await listConversations()
  } catch {
    /* 列表拉不到不影响对话 */
  }
}

function newConversation() {
  conversationId.value = null
  messages.value = []
  error.value = ''
}

async function openConversation(id) {
  if (streaming.value) return
  try {
    const detail = await getConversation(id)
    conversationId.value = detail.id
    messages.value = detail.messages.map((m) => ({
      role: m.role,
      content: m.content,
      sources: m.sources || [],
      showSources: false,
      refused: m.role === 'assistant' && m.content.includes(REFUSAL),
    }))
    error.value = ''
    scrollToBottom()
  } catch (e) {
    error.value = e.message || '加载会话失败'
  }
}

async function removeConversation(conv) {
  if (!confirm(`删除会话「${conv.title || '新会话'}」？`)) return
  try {
    await deleteConversation(conv.id)
    if (conv.id === conversationId.value) newConversation()
    await refreshConversations()
  } catch (e) {
    error.value = e.message || '删除失败'
  }
}

async function send() {
  const question = draft.value.trim()
  if (!question || streaming.value) return

  error.value = ''
  draft.value = ''
  messages.value.push({
    role: 'user', content: question, sources: [], showSources: false,
  })

  // 先塞一个空气泡，delta 到了往里追加 —— 这就是"打字机效果"的实现。
  // 注意要拿引用（bubble），因为 messages 是响应式数组，
  // 后续 push 不会让这个引用失效，但直接改 messages[i] 更容易出错。
  const bubble = {
    role: 'assistant', content: '', sources: [],
    showSources: false, streaming: true, refused: false,
  }
  messages.value.push(bubble)
  streaming.value = true
  scrollToBottom()

  controller = new AbortController()
  try {
    await askStream(
      question,
      conversationId.value,
      (evt) => {
        if (evt.type === 'meta') {
          conversationId.value = evt.conversation_id
          // 引用来源在第一个事件里就到了，不用等生成完
          bubble.sources = evt.sources || []
          scrollToBottom()
        } else if (evt.type === 'delta') {
          bubble.content += evt.text
          scrollToBottom()
        } else if (evt.type === 'done') {
          // 用 done 里的完整答案校正累积结果（丢包时两者会不一致）
          bubble.content = evt.answer
          bubble.refused = evt.refused
          bubble.streaming = false
        } else if (evt.type === 'error') {
          error.value = evt.message || '生成失败'
          bubble.streaming = false
        }
      },
      controller.signal,
    )
  } catch (e) {
    if (e.name === 'AbortError') {
      bubble.streaming = false
    } else if (e.status === 401) {
      window.location.assign('/login')
      return
    } else {
      error.value = e.message || '请求失败'
      bubble.streaming = false
    }
  } finally {
    streaming.value = false
    bubble.streaming = false
    controller = null
    // 一个字都没生成就把空气泡去掉，别留个空框
    if (!bubble.content) {
      messages.value = messages.value.filter((m) => m !== bubble)
    }
    refreshConversations()
  }
}

function stop() {
  if (controller) controller.abort()
}

onMounted(refreshConversations)
</script>

<style scoped>
.chat-layout {
  display: grid;
  grid-template-columns: 240px 1fr;
  gap: 18px;
  height: calc(100vh - 130px);
}

/* ---------- 侧栏 ---------- */
.sidebar {
  display: flex;
  flex-direction: column;
  overflow-y: auto;
}
.sidebar-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 14px;
  border-bottom: 1px solid var(--border);
  position: sticky;
  top: 0;
  background: var(--bg-elevated);
}
.sidebar-empty { padding: 20px 14px; text-align: center; }
.conv-item {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 9px 14px;
  cursor: pointer;
  border-left: 2px solid transparent;
  transition: background 0.12s;
}
.conv-item:hover { background: var(--bg); }
.conv-item.active {
  background: var(--accent-soft);
  border-left-color: var(--accent);
}
.conv-title {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
}
.conv-del {
  border: none;
  background: none;
  color: var(--text-3);
  cursor: pointer;
  font-size: 16px;
  line-height: 1;
  opacity: 0;
  padding: 0 2px;
}
.conv-item:hover .conv-del { opacity: 1; }
.conv-del:hover { color: var(--err); }

/* ---------- 对话区 ---------- */
.chat-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.messages {
  flex: 1;
  overflow-y: auto;
  padding: 4px 2px 16px;
}

.msg { display: flex; gap: 10px; margin-bottom: 18px; }
.msg.user { flex-direction: row-reverse; }
.avatar {
  flex-shrink: 0;
  width: 30px;
  height: 30px;
  border-radius: 8px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  font-weight: 600;
  background: var(--accent-soft);
  color: var(--accent);
}
.msg.user .avatar { background: #eef2f7; color: var(--text-2); }

.bubble-wrap { max-width: 78%; min-width: 0; }
.bubble {
  padding: 10px 14px;
  border-radius: 12px;
  background: #fff;
  border: 1px solid var(--border);
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.65;
}
.msg.user .bubble {
  background: var(--accent);
  border-color: var(--accent);
  color: #fff;
}
.msg.assistant .bubble { box-shadow: var(--shadow-sm); }

/* 打字机光标 */
.caret {
  display: inline-block;
  width: 2px;
  height: 1em;
  background: var(--accent);
  vertical-align: text-bottom;
  margin-left: 2px;
  animation: blink 1s step-end infinite;
}
@keyframes blink { 50% { opacity: 0; } }

.refused-hint {
  margin-top: 6px;
  font-size: 12px;
  color: var(--warn);
}

/* ---------- 引用来源 ---------- */
.sources { margin-top: 8px; }
.sources-head {
  font-size: 12px;
  color: var(--text-2);
  cursor: pointer;
  user-select: none;
}
.sources-head:hover { color: var(--accent); }
.chev { margin-left: 2px; }
.source-list {
  margin-top: 6px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.source {
  padding: 8px 10px;
  background: var(--bg);
  border-radius: 7px;
  border: 1px solid var(--border);
}
.source-head { font-size: 12px; font-weight: 500; }
.source-head .muted { margin-left: 6px; font-weight: 400; }
.source-text {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-2);
  line-height: 1.55;
  max-height: 76px;
  overflow: hidden;
}

/* ---------- 输入区 ---------- */
.composer {
  display: flex;
  gap: 10px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
}
.composer textarea {
  resize: none;
  font-family: inherit;
  line-height: 1.6;
}
.composer .btn { align-self: flex-end; height: 40px; padding: 0 22px; }
.chat-error { margin-top: 10px; margin-bottom: 0; }
.btn-sm { padding: 3px 9px; font-size: 15px; line-height: 1.2; }
</style>
