<template>
  <div class="shell">
    <header class="topbar">
      <div class="brand" @click="$router.push('/documents')">
        <span class="brand-mark">◆</span>
        <span class="brand-name">Enterprise Copilot</span>
      </div>

      <nav class="nav">
        <router-link to="/documents" class="nav-item" active-class="active">文档库</router-link>
        <router-link to="/chat" class="nav-item" active-class="active">智能问答</router-link>
        <router-link to="/projects" class="nav-item" active-class="active">项目</router-link>
        <!-- 管理入口只对 admin / superadmin 显示。
             ⚠️ 这只是体验：真正的拦截在后端 require_role。
                隐藏入口不等于安全，但能避免普通用户点进一个必然 403 的页面。 -->
        <router-link
          v-if="isAdmin"
          to="/admin"
          class="nav-item"
          active-class="active"
        >
          管理
        </router-link>
      </nav>

      <div class="spread" style="gap: 14px">
        <!-- 项目切换器：当前操作的作用域。
             资料和对话都按它隔离 —— 切了它，两边的数据都跟着换。 -->
        <label v-if="projects.items.length" class="project-switch" title="切换项目">
          <span class="project-label">项目</span>
          <select
            class="project-select"
            :value="projects.currentId ?? ''"
            @change="onSwitch"
          >
            <option v-for="p in projects.items" :key="p.id" :value="p.id">
              {{ p.name }}（{{ p.document_count }}）
            </option>
          </select>
        </label>

        <span class="muted" v-if="auth.user">
          {{ auth.user.username }}
          <span class="role">{{ auth.user.role }}</span>
        </span>
        <button class="btn btn-ghost" @click="onLogout">退出</button>
      </div>
    </header>

    <main class="content">
      <!-- ⚠️ 必须用 slot 而不是 router-view：
           路由组件（如 Documents.vue）渲染 AppShell，若这里放 <router-view>
           会再次渲染当前路由组件 -> 无限递归 -> 空白页。 -->
      <slot />
    </main>
  </div>
</template>

<script setup>
import { computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import {
  auth,
  loadMe,
  loadProjects,
  logout,
  projects,
  selectProject,
} from '../api/store'

const router = useRouter()

// 是否显示「管理」入口。与后端 core/roles.py 的 ADMIN_ROLES 一致。
const isAdmin = computed(() =>
  ['admin', 'superadmin'].includes(auth.user?.role || ''),
)

onMounted(async () => {
  await loadMe()
  // 项目列表必须在页面加载时就有：切换器和各页面的作用域都依赖它。
  // 拉取失败不阻断页面 —— 各页面自己的请求会报错，比整页白屏好。
  try {
    await loadProjects()
  } catch {
    /* 各页面会各自报错 */
  }
})

function onSwitch(e) {
  const id = Number(e.target.value)
  selectProject(Number.isInteger(id) ? id : null)
}

function onLogout() {
  logout()
  router.push('/login')
}
</script>

<style scoped>
.shell {
  display: flex;
  flex-direction: column;
  min-height: 100vh;
}

.topbar {
  position: sticky;
  top: 0;
  display: flex;
  align-items: center;
  gap: 32px;
  height: 60px;
  padding: 0 32px;
  background: #fffffff2;
  backdrop-filter: saturate(1.4) blur(8px);
  border-bottom: 1px solid var(--border);
  z-index: 10;
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  cursor: pointer;
  user-select: none;
}
.brand-mark {
  color: var(--accent);
  font-size: 18px;
}
.brand-name {
  font-size: 17px;
  font-weight: 700;
  letter-spacing: 0.2px;
  color: var(--text);
}

.nav {
  display: flex;
  gap: 6px;
  align-self: stretch;
}
.nav-item {
  display: flex;
  align-items: center;
  padding: 0 14px;
  color: var(--text-2);
  font-weight: 500;
  border-bottom: 2px solid transparent;
  transition: color 0.15s, border-color 0.15s;
}
.nav-item:hover {
  color: var(--text);
}
.nav-item.active {
  color: var(--accent);
  border-bottom-color: var(--accent);
}

.role {
  display: inline-block;
  margin-left: 6px;
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 11px;
}

.project-switch {
  display: flex;
  align-items: center;
  gap: 6px;
}
.project-label {
  font-size: 12px;
  color: var(--text-2);
}
.project-select {
  max-width: 200px;
  padding: 5px 8px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: #fff;
  color: var(--text);
  font-size: 13px;
  cursor: pointer;
}
.project-select:focus {
  outline: none;
  border-color: var(--accent);
}

.topbar .spread {
  margin-left: auto;
}

.content {
  flex: 1;
  padding: 28px 32px 48px;
  max-width: 1200px;
  width: 100%;
  margin: 0 auto;
}
</style>
