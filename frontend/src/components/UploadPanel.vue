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

  <!-- 网址导入：校园通知的主入口。
       ⚠️ 与上传分开一块，因为它是**另一种来源**，不是"另一种文件格式" ——
          用户找的是"导入一条通知"，不是"上传一个文件"。 -->
  <div class="url-card">
    <div class="url-head">
      <span class="url-icon">🔗</span>
      <div>
        <div class="url-title">从网址导入</div>
        <div class="url-sub muted">
          粘贴通知/新闻页面的链接，自动抓取正文与附件
        </div>
      </div>
    </div>

    <div class="url-row">
      <input
        v-model="urlInput"
        class="url-input"
        type="url"
        placeholder="https://…"
        :disabled="urlBusy"
        @keyup.enter="onImportUrl"
      />
      <label class="url-check">
        <input v-model="withAttachments" type="checkbox" :disabled="urlBusy" />
        连带附件
      </label>
      <button class="btn btn-primary" :disabled="urlBusy || !urlInput.trim()" @click="onImportUrl">
        {{ urlBusy ? '抓取中…' : '导入' }}
      </button>
    </div>

    <div v-if="urlError" class="alert error url-error">{{ urlError }}</div>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { uploadDocument } from '../api/documents'
import { importFromUrl } from '../api/ingest'

const emit = defineEmits(['uploaded'])
const input = ref(null)
const dragging = ref(false)
const uploading = ref(null)

const urlInput = ref('')
const withAttachments = ref(true)
const urlBusy = ref(false)
const urlError = ref('')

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

async function onImportUrl() {
  const url = urlInput.value.trim()
  if (!url || urlBusy.value) return
  urlBusy.value = true
  urlError.value = ''
  try {
    // 返回的是**列表**：正文 + 附件，各是一条资料
    const docs = await importFromUrl(url, { includeAttachments: withAttachments.value })
    docs.forEach((d) => emit('uploaded', d))
    urlInput.value = ''
  } catch (e) {
    // 后端会区分 UNSAFE_URL（内网/非 http）与 FETCH_ERROR（对方站点问题），
    // 直接把 message 显示出来 —— 两者的处理方式完全不同。
    urlError.value = e.message || '导入失败'
  } finally {
    urlBusy.value = false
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

/* ---- 网址导入 ---- */
.url-card {
  margin-top: 12px;
  padding: 16px 18px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: #fff;
}
.url-head {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-bottom: 12px;
}
.url-icon { font-size: 18px; line-height: 1.4; }
.url-title { font-weight: 600; color: var(--text); }
.url-sub { font-size: 13px; margin-top: 2px; }

.url-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.url-input {
  flex: 1;
  min-width: 0;
  padding: 9px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 14px;
  color: var(--text);
}
.url-input:focus {
  outline: none;
  border-color: var(--accent);
}
.url-check {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 13px;
  color: var(--text-2);
  white-space: nowrap;
  cursor: pointer;
}
.url-error { margin-top: 10px; }
</style>