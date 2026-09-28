<template>
  <div
    class="upload-card"
    :class="{ dragging }"
    @dragover.prevent="dragging = true"
    @dragleave.prevent="dragging = false"
    @drop.prevent="onDrop"
  >
    <input ref="input" type="file" class="file-input" @change="onPick" />

    <template v-if="!uploading">
      <div class="upload-icon">↑</div>
      <div class="upload-title">拖拽文件到此处，或点击选择</div>
      <div class="upload-sub">支持 PDF / DOCX / TXT / MD，单个不超过 50 MB</div>
      <button class="btn btn-primary select-btn" @click="input?.click()">选择文件</button>
    </template>

    <template v-else>
      <div class="spinner"></div>
      <div class="upload-title">{{ uploading.name }}</div>
      <div class="upload-sub">正在上传并启用知识库后台处理…</div>
    </template>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { uploadDocument } from '../api/documents'

const emit = defineEmits(['uploaded'])
const input = ref(null)
const dragging = ref(false)
const uploading = ref(null)

function onPick(e) {
  const file = e.target.files?.[0]
  if (file) doUpload(file)
  e.target.value = ''
}

function onDrop(e) {
  dragging.value = false
  const file = e.dataTransfer?.files?.[0]
  if (file) doUpload(file)
}

async function doUpload(file) {
  uploading.value = file
  try {
    const doc = await uploadDocument(file)
    emit('uploaded', doc)
  } finally {
    uploading.value = null
  }
}
</script>

<style scoped>
.upload-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 40px 24px;
  border: 1.5px dashed var(--border);
  border-radius: var(--radius);
  background: #fbfcfe;
  transition: border-color 0.15s, background 0.15s;
  cursor: pointer;
}
.upload-card:hover,
.upload-card.dragging {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.file-input { display: none; }
.upload-icon {
  width: 46px;
  height: 46px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 24px;
  margin-bottom: 6px;
}
.upload-title { font-weight: 600; color: var(--text); }
.upload-sub { color: var(--text-3); font-size: 13px; }
.select-btn { margin-top: 8px; }
</style>