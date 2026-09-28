<template>
  <div class="doc-list">
    <div v-if="docs.length === 0 && !loading" class="empty-state">
      <div class="icon">🗂️</div>
      <p>还没有文档</p>
      <p class="muted">上传后会自动完成解析、切分与向量化</p>
    </div>

    <div class="doc-row" v-for="doc in docs" :key="doc.id">
      <div class="doc-main">
        <div class="doc-name" :title="doc.filename">{{ doc.filename }}</div>
        <div class="doc-meta muted">
          {{ sizeText(doc.size_bytes) }}
          <span v-if="doc.chunk_count !== undefined">· {{ doc.chunk_count }} 个片段</span>
          <span>·</span>
          {{ timeText(doc.created_at) }}
        </div>
      </div>

      <div class="doc-side row">
        <span :class="['badge', 'badge-' + doc.status]">{{ statusText(doc.status) }}</span>
        <button
          v-if="doc.status === 'failed'"
          class="btn btn-ghost btn-sm"
          title="重新处理"
          :disabled="busyId === doc.id"
          @click="$emit('retry', doc)"
        >重试</button>
        <button
          class="btn btn-ghost btn-sm danger"
          title="删除"
          :disabled="busyId === doc.id"
          @click="$emit('remove', doc)"
        >删除</button>
      </div>
    </div>
  </div>
</template>

<script setup>
defineProps({
  docs: { type: Array, default: () => [] },
  loading: { type: Boolean, default: false },
  busyId: { type: Number, default: null },
})
defineEmits(['retry', 'remove'])

function sizeText(bytes) {
  if (bytes == null) return ''
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(0) + ' KB'
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB'
}

const STATUS_TEXT = {
  pending: '等待处理',
  parsing: '解析中',
  embedding: '向量化中',
  ready: '就绪',
  failed: '失败',
}
function statusText(s) {
  return STATUS_TEXT[s] || s
}

function timeText(iso) {
  if (!iso) return ''
  const d = new Date(iso)
  if (isNaN(d)) return ''
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}
</script>

<style scoped>
.doc-list { margin-top: 4px; }
.doc-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 16px 4px;
  border-bottom: 1px solid var(--border);
}
.doc-row:last-child { border-bottom: none; }
.doc-main { min-width: 0; }
.doc-name {
  font-weight: 500;
  color: var(--text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 460px;
}
.doc-meta { margin-top: 3px; display: flex; gap: 6px; align-items: center; }
.doc-side { flex-shrink: 0; }
.btn-sm { padding: 5px 10px; font-size: 13px; }
</style>