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
      </nav>

      <div class="spread" style="gap: 14px">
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
import { onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { auth, loadMe, logout } from '../api/store'

const router = useRouter()

onMounted(loadMe)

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