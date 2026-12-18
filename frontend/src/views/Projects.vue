<template>
  <AppShell>
    <div class="page-head">
      <div>
        <h1>项目</h1>
        <p class="muted">
          每个项目有自己独立的资料和对话，互不干扰。切换项目在右上角。
        </p>
      </div>
      <button class="btn btn-primary" @click="onCreate">新建项目</button>
    </div>

    <div v-if="error" class="alert error">{{ error }}</div>

    <section class="card">
      <div v-if="projects.loading && !projects.items.length" class="loading-row">
        <span class="spinner"></span>
      </div>

      <div v-else-if="!projects.items.length" class="empty muted">
        还没有项目。点「新建项目」开始。
      </div>

      <div
        v-for="p in projects.items"
        :key="p.id"
        :class="['project-row', p.id === projects.currentId && 'current']"
      >
        <div class="project-main">
          <div class="project-name">
            {{ p.name }}
            <span v-if="p.id === projects.currentId" class="badge badge-current">当前</span>
          </div>
          <div class="muted project-meta">
            {{ p.document_count }} 个文件 · 创建于 {{ formatDate(p.created_at) }}
          </div>
        </div>

        <div class="project-actions">
          <button
            v-if="p.id !== projects.currentId"
            class="btn btn-ghost btn-sm"
            @click="onUse(p)"
          >
            切换到
          </button>
          <button class="btn btn-ghost btn-sm" @click="onRename(p)">重命名</button>
          <button class="btn btn-ghost btn-sm danger" @click="onDelete(p)">删除</button>
        </div>
      </div>
    </section>
  </AppShell>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import AppShell from '../components/AppShell.vue'
import {
  createProject,
  deleteProject,
  renameProject,
} from '../api/projects'
import { confirmDialog, promptDialog } from '../api/dialog'
import { loadProjects, projects, selectProject } from '../api/store'

const error = ref('')

onMounted(refresh)

async function refresh() {
  try {
    await loadProjects()
    error.value = ''
  } catch (e) {
    error.value = e.message || '加载失败'
  }
}

function formatDate(iso) {
  if (!iso) return '—'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleDateString('zh-CN')
}

// ⚠️ 这里**不能**用 window.prompt：它在部分浏览器/扩展/嵌入环境里会被阻止，
//    返回 null，而"null 就直接 return"会让按钮看起来完全没反应。
//    见 api/dialog.js 顶部的说明（这是真实发生过的 bug）。
const nameRule = (v) => {
  const name = (v || '').trim()
  if (!name) return '项目名不能为空'
  if (name.length > 100) return '项目名不能超过 100 个字符'
  return ''
}

async function onCreate() {
  const name = await promptDialog({
    title: '新建项目',
    message: '新项目里的资料和对话与其他项目完全隔离。',
    placeholder: '例如：校园通知',
    okText: '创建',
    validate: nameRule,
  })
  if (name == null) return // 用户取消

  try {
    const created = await createProject(name)
    await refresh()
    // 新建后直接切过去 —— 用户建项目就是为了往里放东西，
    // 不切的话他会在旧项目里上传，然后奇怪"东西怎么跑到别的项目了"。
    selectProject(created.id)
    error.value = ''
  } catch (e) {
    error.value = e.message || '创建失败'
  }
}

async function onRename(p) {
  const name = await promptDialog({
    title: '重命名项目',
    value: p.name,
    placeholder: '项目名',
    okText: '保存',
    validate: nameRule,
  })
  if (name == null || name === p.name) return

  try {
    await renameProject(p.id, name)
    await refresh()
    error.value = ''
  } catch (e) {
    error.value = e.message || '重命名失败'
  }
}

async function onDelete(p) {
  // ⚠️ 确认文案必须说清"连带删除"，不能只说"确定删除吗" ——
  //    用户会以为只删项目本身，结果资料和对话一起没了。
  const ok = await confirmDialog({
    title: '删除项目',
    message:
      `删除「${p.name}」？\n\n` +
      `里面的 ${p.document_count} 个文件、以及全部对话记录都会一起删除，` +
      `且无法恢复。`,
    okText: '确认删除',
  })
  if (!ok) return

  try {
    await deleteProject(p.id)
    await refresh()
    error.value = ''
  } catch (e) {
    error.value = e.message || '删除失败'
  }
}

function onUse(p) {
  selectProject(p.id)
}
</script>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 20px;
}
.page-head h1 {
  font-size: 22px;
  margin: 0 0 6px;
}
.page-head .muted {
  margin: 0;
  font-size: 13px;
}

.card {
  padding: 8px 0;
}

.loading-row,
.empty {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 32px;
  font-size: 13px;
}

.project-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 14px 20px;
  border-bottom: 1px solid var(--border);
}
.project-row:last-child {
  border-bottom: none;
}
.project-row.current {
  background: var(--accent-soft);
}

.project-name {
  font-weight: 600;
  display: flex;
  align-items: center;
  gap: 8px;
}
.project-meta {
  font-size: 12px;
  margin-top: 4px;
}

.badge-current {
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--accent);
  color: #fff;
  font-size: 11px;
  font-weight: 500;
}

.project-actions {
  display: flex;
  gap: 8px;
  flex-shrink: 0;
}
.project-actions .danger {
  color: #c0392b;
}
</style>
