<template>
  <AppShell>
    <div class="page-head">
      <div>
        <h1>文档库</h1>
        <p class="muted">上传文档后自动完成 解析 → 切分 → 向量化，供智能问答检索</p>
      </div>
    </div>

    <div v-if="error" class="alert error">{{ error }}</div>

    <UploadPanel class="upload" @uploaded="onUploaded" />

    <section class="card list-card">
      <div class="list-head spread">
        <strong>全部文档</strong>
        <span class="muted">{{ docs.length }} 个</span>
      </div>
      <DocumentList
        :docs="docs"
        :loading="loading"
        :busy-id="busyId"
        @retry="onRetry"
        @remove="onRemove"
      />
      <div v-if="loading && !docs.length" class="loading-row">
        <span class="spinner"></span>
      </div>
    </section>
  </AppShell>
</template>

<script setup>
import { ref, onMounted, onUnmounted } from 'vue'
import AppShell from '../components/AppShell.vue'
import UploadPanel from '../components/UploadPanel.vue'
import DocumentList from '../components/DocumentList.vue'
import { listDocuments, deleteDocument, retryDocument } from '../api/documents'

const docs = ref([])
const loading = ref(false)
const error = ref('')
const busyId = ref(null)

const POLL_MS = 2500
let timer = null

// 是否还有文档处于进行中状态（需要轮询）
const inProgress = () =>
  docs.value.some((d) => ['pending', 'parsing', 'embedding'].includes(d.status))

async function load() {
  try {
    loading.value = true
    docs.value = await listDocuments({ limit: 100 })
    error.value = ''
  } catch (e) {
    error.value = e.message || '加载失败'
  } finally {
    loading.value = false
  }
}

function onUploaded(doc) {
  docs.value.unshift(doc)
  ensurePolling()
}

async function onRetry(doc) {
  busyId.value = doc.id
  try {
    await retryDocument(doc.id)
    await load()
  } catch (e) {
    error.value = e.message || '重试失败'
  } finally {
    busyId.value = null
  }
}

async function onRemove(doc) {
  if (!confirm(`确定删除「${doc.filename}」？向量片段与磁盘文件会一并清除。`)) return
  busyId.value = doc.id
  try {
    await deleteDocument(doc.id)
    docs.value = docs.value.filter((d) => d.id !== doc.id)
  } catch (e) {
    error.value = e.message || '删除失败'
  } finally {
    busyId.value = null
  }
}

function ensurePolling() {
  if (!timer && inProgress()) {
    timer = setInterval(async () => {
      await load()
      if (!inProgress()) stopPolling()
    }, POLL_MS)
  }
}
function stopPolling() {
  if (timer) {
    clearInterval(timer)
    timer = null
  }
}

onMounted(async () => {
  await load()
  if (inProgress()) ensurePolling()
})
onUnmounted(stopPolling)
</script>

<style scoped>
.page-head { margin-bottom: 20px; }
.page-head h1 { margin: 0; font-size: 24px; }
.page-head p { margin: 4px 0 0; }
.upload { margin-bottom: 22px; }
.list-card { overflow: hidden; }
.list-head { padding: 14px 18px; border-bottom: 1px solid var(--border); }
.loading-row {
  display: flex;
  justify-content: center;
  padding: 24px 0;
}
</style>