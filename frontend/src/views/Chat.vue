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
                <span v-if="m.pending" class="pending">
                  <span class="spinner"></span>正在查询…
                </span>
                <span class="text">{{ m.content }}</span
                ><span v-if="m.streaming && m.content" class="caret"></span>
              </div>

              <div v-if="m.refused" class="refused-hint">
                知识库里没有找到相关资料。可以换个说法，或先上传相关文档。
              </div>

              <div v-if="m.truncated" class="truncated-hint">
                ⚠️ 达到步数上限，没能查完。建议把问题拆得更具体一些。
              </div>

              <!-- 工具调用轨迹（agent 模式）。
                   与「引用来源」分开两块：一个说的是"查了哪个工具"，
                   一个说的是"依据了哪段原文"，语义不同（见 3.5）。 -->
              <div v-if="m.toolCalls && m.toolCalls.length" class="tools">
                <div class="tools-head" @click="m.showTools = !m.showTools">
                  工具调用 {{ m.toolCalls.length }} 次
                  <span class="muted">{{ m.toolCalls.filter(t => t.ok === false).length ? '（有失败）' : '' }}</span>
                  <span class="chev">{{ m.showTools ? '▾' : '▸' }}</span>
                </div>
                <div v-if="m.showTools" class="tool-list">
                  <div
                    v-for="(t, j) in m.toolCalls"
                    :key="j"
                    :class="['tool', t.ok === false && 'tool-failed']"
                  >
                    <div class="tool-head">
                      [{{ j + 1 }}] {{ t.name }}
                      <span
                        :class="['badge',
                                 t.running ? 'badge-run' : (t.ok ? 'badge-ok' : 'badge-bad')]"
                      >
                        {{ t.running ? '执行中' : (t.ok ? '成功' : '失败') }}
                      </span>
                      <span v-if="t.ms != null" class="muted">{{ t.ms }}ms</span>
                    </div>
                    <div class="tool-line">
                      <span class="muted">参数</span> {{ formatArgs(t.args) }}
                    </div>
                    <!-- 实际检索用的问题。与参数不同 = 工具内部做了追问改写，
                         这是排查"检索为什么没命中"的关键线索。 -->
                    <div v-if="rewrittenQuery(t)" class="tool-line">
                      <span class="muted">实际检索</span> {{ t.meta.search_query }}
                    </div>
                    <div v-if="t.ok === false" class="tool-line tool-err">{{ t.result_summary }}</div>
                  </div>
                </div>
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
          <div class="composer-main">
            <!-- 模式开关。默认 RAG（与后端默认值一致）—— 它更快更便宜，
                 Agent 只在需要查业务数据时才用得上。 -->
            <div class="mode-row">
              <div class="mode-switch" role="group" aria-label="问答模式">
                <button
                  :class="['mode-btn', mode === 'rag' && 'active']"
                  :disabled="streaming"
                  title="固定流水线：改写 → 检索 → 生成。快、便宜，只能查文档库"
                  @click="setMode('rag')"
                >
                  RAG
                </button>
                <button
                  :class="['mode-btn', mode === 'agent' && 'active']"
                  :disabled="streaming"
                  title="由模型决定调用哪些工具（知识库 / 我的档案 / 我的请假记录）。更慢也更贵"
                  @click="setMode('agent')"
                >
                  Agent
                </button>
              </div>
              <span class="muted mode-hint">{{ modeHint }}</span>
            </div>
            <textarea
              v-model="draft"
              class="input"
              rows="2"
              :placeholder="mode === 'agent'
                ? '问点什么…（Agent 可以查你的档案和请假记录）'
                : '问点什么…（Enter 发送，Shift+Enter 换行）'"
              :disabled="streaming"
              @keydown.enter.exact.prevent="send"
            ></textarea>
          </div>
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
import { computed, ref, nextTick, onMounted, watch } from 'vue'
import AppShell from '../components/AppShell.vue'
import {
  askStream, deleteConversation, getConversation, listConversations,
} from '../api/chat'
import { confirmDialog } from '../api/dialog'
import { projects } from '../api/store'

const REFUSAL = '根据现有资料无法回答'

// 模式存在 localStorage：用户选了一次 Agent，下次进来还是 Agent。
// 不存的话每次刷新都跳回默认值，很烦。
const MODE_KEY = 'chat_mode'

const conversations = ref([])
const conversationId = ref(null)
const messages = ref([])
const draft = ref('')
const streaming = ref(false)
const error = ref('')
const scrollBox = ref(null)
const mode = ref(localStorage.getItem(MODE_KEY) === 'agent' ? 'agent' : 'rag')

const modeHint = computed(() =>
  mode.value === 'agent'
    ? '模型自行决定调哪些工具，更慢也更贵'
    : '固定流水线，只查文档库',
)

let controller = null

function setMode(next) {
  if (streaming.value || next === mode.value) return
  mode.value = next
  localStorage.setItem(MODE_KEY, next)
}

/** 把工具参数压成一行，便于扫读。 */
function formatArgs(args) {
  const entries = Object.entries(args || {})
  if (!entries.length) return '（无参数）'
  return entries.map(([k, v]) => `${k}=${JSON.stringify(v)}`).join('  ')
}

/**
 * 工具是否在内部改写了检索用的问题。
 *
 * 与参数不同 = Knowledge 工具做了追问补全（实测最高 182 倍提升）。
 * 这是排查"检索为什么没命中"的关键线索，所以单独显示一行。
 */
function rewrittenQuery(trace) {
  const meta = trace.meta || {}
  const asked = (trace.args || {}).query
  return Boolean(meta.search_query && asked && meta.search_query !== asked)
}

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
      // 历史里的工具轨迹（agent 模式的消息才有；rag 模式是 null）
      toolCalls: m.tool_calls || [],
      showSources: false,
      showTools: false,
      // ⚠️ truncated 没有落库（它是本次运行的属性，不是消息的属性），
      //    所以从历史打开时不显示那条提示。答案正文里本来就说明了
      //    "没能在限定步数内给出完整答案"，信息没丢。
      truncated: false,
      refused: m.role === 'assistant' && m.content.includes(REFUSAL),
    }))
    error.value = ''
    scrollToBottom()
  } catch (e) {
    error.value = e.message || '加载会话失败'
  }
}

async function removeConversation(conv) {
  // ⚠️ 同 Documents：window.confirm 被阻止时返回 false，删除会"没反应"。
  const ok = await confirmDialog({
    title: '删除会话',
    message: `删除会话「${conv.title || '新会话'}」？\n\n这一轮的问答记录会一起删除。`,
    okText: '确认删除',
  })
  if (!ok) return
  try {
    await deleteConversation(conv.id)
    if (conv.id === conversationId.value) newConversation()
    await refreshConversations()
  } catch (e) {
    error.value = e.message || '删除失败'
  }
}

/**
 * 把流式来的工具事件写进气泡的轨迹里。
 *
 * 用事件里的 `index` 定位（从 1 开始）：模型可能连着调多个工具，
 * 甚至同名工具调多次 —— 只按名字配不上。
 */
function upsertToolCall(bubble, evt) {
  const i = Math.max(0, (evt.index ?? bubble.toolCalls.length + 1) - 1)
  while (bubble.toolCalls.length <= i) bubble.toolCalls.push({})

  if (evt.type === 'tool_call') {
    bubble.toolCalls[i] = {
      name: evt.name,
      args: evt.args || {},
      // ok=null 表示"正在执行" —— 与"执行完但失败"（false）必须区分
      ok: null,
      running: true,
      ms: null,
      meta: {},
    }
  } else {
    const prev = bubble.toolCalls[i] || {}
    bubble.toolCalls[i] = {
      ...prev,
      name: evt.name,
      ok: evt.ok,
      running: false,
      ms: evt.ms,
      result_summary: evt.summary || '',
      meta: evt.meta || {},
    }
  }
  // 一有工具在跑就展开面板 —— 用户切到 Agent 模式就是想看它查了什么
  bubble.showTools = true
}

/**
 * 流式提问（rag 与 agent 共用）。
 *
 * agent 模式的事件序列：tool_call → tool_result（可能多轮）→ meta → delta → done
 * rag 模式：meta → delta → done（老行为，未改动）
 */
async function sendStream(question, bubble, signal, mode) {
  await askStream(
    question,
    conversationId.value,
    (evt) => {
      // 收到任何事件都说明"没卡住"，撤掉等待提示
      bubble.pending = false

      if (evt.type === 'meta') {
        conversationId.value = evt.conversation_id
        // rag 模式下引用来源在第一个事件里就到了；agent 模式下它最后才到
        bubble.sources = evt.sources || []
        bubble.retrieved = evt.retrieved
        scrollToBottom()
      } else if (evt.type === 'delta') {
        bubble.content += evt.text
        scrollToBottom()
      } else if (evt.type === 'tool_call' || evt.type === 'tool_result') {
        upsertToolCall(bubble, evt)
        scrollToBottom()
      } else if (evt.type === 'done') {
        // 用 done 里的完整答案校正累积结果（丢包时两者会不一致）
        bubble.content = evt.answer
        bubble.refused = evt.refused
        bubble.streaming = false
        scrollToBottom()
      } else if (evt.type === 'error') {
        error.value = evt.message || '生成失败'
        bubble.streaming = false
      }
      // 不认识的 type 直接忽略 —— 协议新增事件时不该强制升级前端
    },
    signal,
    mode,
  )
}

async function send() {
  const question = draft.value.trim()
  if (!question || streaming.value) return

  error.value = ''
  draft.value = ''
  messages.value.push({
    role: 'user', content: question, sources: [], toolCalls: [],
    showSources: false, showTools: false,
  })

  // 先塞一个空气泡，delta 到了往里追加 —— 这就是"打字机效果"的实现。
  // 注意要拿引用（bubble），因为 messages 是响应式数组，
  // 后续 push 不会让这个引用失效，但直接改 messages[i] 更容易出错。
  const bubble = {
    role: 'assistant', content: '', sources: [], toolCalls: [],
    showSources: false, showTools: false,
    streaming: true,
    // agent 模式先显示"正在查询…"：第一个事件（可能是 tool_call）之前
    // 界面上什么都没有，用户会以为卡死。rag 的 delta 来得快，不需要。
    pending: mode.value === 'agent',
    refused: false, truncated: false,
  }
  messages.value.push(bubble)
  streaming.value = true
  scrollToBottom()

  controller = new AbortController()
  try {
    await sendStream(question, bubble, controller.signal, mode.value)
  } catch (e) {
    if (e.name === 'AbortError') {
      /* 用户点了停止：保留已经拿到的内容 */
    } else if (e.status === 401) {
      window.location.assign('/login')
      return
    } else {
      error.value = e.message || '请求失败'
    }
  } finally {
    streaming.value = false
    bubble.streaming = false
    bubble.pending = false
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

// 切换项目 -> 会话列表和当前对话都要换掉。
//
// ⚠️ 必须清掉 `conversationId`：不清的话，下一次提问会带着
//    上一个项目的会话 id 发出去，后端会返回 404（会话不属于这个项目）——
//    用户看到的是"提问突然报错了"，而不是"项目切了"。
watch(
  () => projects.currentId,
  async () => {
    newConversation()
    await refreshConversations()
  },
)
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

/* ---------- Agent 等待提示 ---------- */
.pending {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--text-2);
  font-size: 13px;
}
/* Agent 是非流式的，一次请求要等几秒 —— 没有转圈用户会以为卡死了 */
.spinner {
  width: 11px;
  height: 11px;
  border: 2px solid var(--border);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 0.7s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }

.truncated-hint {
  margin-top: 6px;
  font-size: 12px;
  color: var(--warn);
}

/* ---------- 工具调用轨迹（agent 模式） ---------- */
.tools { margin-top: 8px; }
.tools-head {
  font-size: 12px;
  color: var(--text-2);
  cursor: pointer;
  user-select: none;
}
.tools-head:hover { color: var(--accent); }
.tool-list {
  margin-top: 6px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.tool {
  padding: 8px 10px;
  background: var(--bg);
  border-radius: 7px;
  border: 1px solid var(--border);
}
.tool-failed { border-color: var(--err); }
.tool-head {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 500;
}
.tool-head .muted { font-weight: 400; margin-left: auto; }
.badge {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 999px;
  font-weight: 400;
}
.badge-ok { background: #e6f6ec; color: #1a7f45; }
.badge-bad { background: #fdecec; color: var(--err); }
.badge-run { background: var(--accent-soft); color: var(--accent); }
.tool-line {
  margin-top: 3px;
  font-size: 12px;
  color: var(--text-2);
  word-break: break-word;
}
.tool-line .muted { margin-right: 4px; }
.tool-err { color: var(--err); }

/* ---------- 输入区 ---------- */
.composer {
  display: flex;
  gap: 10px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
  align-items: flex-end;
}
.composer-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.mode-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.mode-switch {
  display: inline-flex;
  border: 1px solid var(--border);
  border-radius: 7px;
  overflow: hidden;
}
.mode-btn {
  border: none;
  background: transparent;
  padding: 3px 12px;
  font-size: 12px;
  font-family: inherit;
  color: var(--text-2);
  cursor: pointer;
}
.mode-btn:hover:not(:disabled) { background: var(--bg); }
.mode-btn.active { background: var(--accent); color: #fff; }
.mode-btn:disabled { cursor: not-allowed; opacity: 0.6; }
.mode-hint { font-size: 12px; }
.composer textarea {
  resize: none;
  font-family: inherit;
  line-height: 1.6;
}
.composer .btn { height: 40px; padding: 0 22px; }
.chat-error { margin-top: 10px; margin-bottom: 0; }
.btn-sm { padding: 3px 9px; font-size: 15px; line-height: 1.2; }
</style>
