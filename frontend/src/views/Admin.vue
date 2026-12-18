<template>
  <AppShell>
    <div class="page-head">
      <div>
        <h1>管理</h1>
        <p class="muted">
          账号与全局统计。<span class="warn">这里看不到任何人的资料内容</span> ——
          只给数字和账号状态。
        </p>
      </div>
    </div>

    <div v-if="error" class="alert error">{{ error }}</div>

    <!-- 统计 -->
    <section v-if="stats" class="stat-grid">
      <div class="stat card">
        <div class="stat-label">用户</div>
        <div class="stat-value">{{ stats.users.total }}</div>
        <div class="stat-sub muted">
          启用 {{ stats.users.active }}
          <span v-for="(n, r) in stats.users.by_role" :key="r"> · {{ r }} {{ n }}</span>
        </div>
      </div>
      <div class="stat card">
        <div class="stat-label">项目</div>
        <div class="stat-value">{{ stats.projects.total }}</div>
        <div class="stat-sub muted">每个用户可有多个</div>
      </div>
      <div class="stat card">
        <div class="stat-label">文档</div>
        <div class="stat-value">{{ stats.documents.total }}</div>
        <div class="stat-sub muted">
          就绪 {{ stats.documents.ready }} ·
          <span :class="stats.documents.failed ? 'bad' : ''">
            失败 {{ stats.documents.failed }}
          </span>
        </div>
      </div>
      <div class="stat card">
        <div class="stat-label">对话</div>
        <div class="stat-value">{{ stats.conversations.total }}</div>
        <div class="stat-sub muted">{{ stats.conversations.messages }} 条消息</div>
      </div>
    </section>

    <!-- 用户列表 -->
    <section class="card list-card">
      <div class="list-head spread">
        <div class="spread" style="gap: 10px">
          <strong>用户</strong>
          <span class="muted">共 {{ total }} 个</span>
        </div>
        <div class="spread" style="gap: 8px">
          <input
            v-model="keyword"
            class="search"
            placeholder="搜索用户名 / 邮箱"
            @keyup.enter="reload(0)"
          />
          <button class="btn btn-ghost btn-sm" @click="reload(0)">搜索</button>
        </div>
      </div>

      <div v-if="loading && !users.length" class="loading-row">
        <span class="spinner"></span>
      </div>

      <table v-else class="user-table">
        <thead>
          <tr>
            <th>ID</th>
            <th>用户名</th>
            <th>角色</th>
            <th>状态</th>
            <th>注册时间</th>
            <th class="right">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="u in users" :key="u.id" :class="{ 'is-me': u.id === myId, muted: !u.is_active }">
            <td class="mono">{{ u.id }}</td>
            <td>
              {{ u.username }}
              <span v-if="u.id === myId" class="badge badge-me">我</span>
            </td>
            <td>
              <span :class="['badge', 'badge-' + u.role]">{{ u.role }}</span>
            </td>
            <td>
              <span :class="['dot', u.is_active ? 'dot-on' : 'dot-off']"></span>
              {{ u.is_active ? '启用' : '已停用' }}
            </td>
            <td class="muted">{{ formatDate(u.created_at) }}</td>
            <td class="right actions">
              <!-- 自己那一行不给按钮：后端也会拒（409），但界面上不该让人点 -->
              <template v-if="u.id !== myId">
                <select
                  class="role-select"
                  :value="u.role"
                  :disabled="busyId === u.id || !canManage(u)"
                  @change="onRole(u, $event.target.value)"
                >
                  <option v-for="r in assignableRoles" :key="r" :value="r">{{ r }}</option>
                </select>
                <button
                  class="btn btn-ghost btn-sm"
                  :disabled="busyId === u.id || !canManage(u)"
                  @click="onToggleActive(u)"
                >
                  {{ u.is_active ? '停用' : '启用' }}
                </button>
              </template>
              <span v-else class="muted tiny">不能改自己</span>
            </td>
          </tr>
        </tbody>
      </table>

      <div class="pager spread">
        <button class="btn btn-ghost btn-sm" :disabled="offset === 0" @click="reload(offset - limit)">
          上一页
        </button>
        <span class="muted tiny">
          第 {{ Math.floor(offset / limit) + 1 }} 页 / 共 {{ Math.max(1, Math.ceil(total / limit)) }} 页
        </span>
        <button
          class="btn btn-ghost btn-sm"
          :disabled="offset + limit >= total"
          @click="reload(offset + limit)"
        >
          下一页
        </button>
      </div>
    </section>
  </AppShell>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import AppShell from '../components/AppShell.vue'
import { getStats, listUsers, updateUserActive, updateUserRole } from '../api/admin'
import { confirmDialog } from '../api/dialog'
import { auth } from '../api/store'

const users = ref([])
const total = ref(0)
const stats = ref(null)
const loading = ref(false)
const error = ref('')
const keyword = ref('')
const busyId = ref(null)

const limit = ref(20)
const offset = ref(0)

const myId = computed(() => auth.user?.id)
const myRole = computed(() => auth.user?.role || 'employee')

// 角色等级（与后端 core/roles.py 保持一致）。
// ⚠️ 前端只用它来**禁用按钮**，不是权限判断 —— 真正的拦截在后端。
const LEVEL = { employee: 0, admin: 1, superadmin: 2 }

/** 我能把别人设成哪些角色：不超过自己等级。 */
const assignableRoles = computed(() =>
  ['employee', 'admin', 'superadmin'].filter((r) => LEVEL[r] <= LEVEL[myRole.value]),
)

/**
 * 我能不能管这一行：目标等级必须**严格低于**自己。
 *
 * ⚠️ 与后端同一条规则。后端拒绝时返回 409，但界面上提前禁用更清楚 ——
 *    否则用户点一下才被告知"不行"。
 */
function canManage(u) {
  return LEVEL[u.role] < LEVEL[myRole.value]
}

function formatDate(iso) {
  if (!iso) return '—'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString('zh-CN')
}

async function reload(nextOffset = offset.value) {
  loading.value = true
  try {
    const data = await listUsers({
      limit: limit.value,
      offset: nextOffset,
      keyword: keyword.value.trim(),
    })
    users.value = data.items
    total.value = data.total
    offset.value = data.offset
    error.value = ''
  } catch (e) {
    error.value = e.message || '加载失败'
  } finally {
    loading.value = false
  }
}

async function loadStats() {
  try {
    stats.value = await getStats()
  } catch {
    /* 统计拉不到不影响用户列表 */
  }
}

async function onRole(u, role) {
  if (role === u.role) return
  busyId.value = u.id
  try {
    const updated = await updateUserRole(u.id, role)
    Object.assign(u, updated)
    error.value = ''
    await loadStats()
  } catch (e) {
    // 409 通常是"同级不能互改"或"会锁死系统"，把后端的话直接显示出来
    error.value = e.message || '修改失败'
    await reload() // 失败时回滚界面（下拉框已经变了）
  } finally {
    busyId.value = null
  }
}

async function onToggleActive(u) {
  const next = !u.is_active
  // ⚠️ 停用要二次确认：它会立刻把对方踢下线（旧 token 马上失效）。
  //    启用不需要确认 —— 那是恢复性操作。
  if (!next) {
    // ⚠️ 不用 window.confirm：被阻止时返回 false，按钮会"没反应"。
    const ok = await confirmDialog({
      title: '停用账号',
      message: `停用「${u.username}」？\n\n对方会立刻退出登录。数据保留，可随时重新启用。`,
      okText: '确认停用',
    })
    if (!ok) return
  }
  busyId.value = u.id
  try {
    const updated = await updateUserActive(u.id, next)
    Object.assign(u, updated)
    error.value = ''
    await loadStats()
  } catch (e) {
    error.value = e.message || '操作失败'
  } finally {
    busyId.value = null
  }
}

onMounted(async () => {
  await reload(0)
  await loadStats()
})
</script>

<style scoped>
.page-head { margin-bottom: 20px; }
.page-head h1 { margin: 0; font-size: 24px; }
.page-head p { margin: 4px 0 0; }
.warn { color: #b45309; }

.stat-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 14px;
  margin-bottom: 20px;
}
.stat { padding: 16px 18px; }
.stat-label { font-size: 12px; color: var(--text-2); }
.stat-value { font-size: 26px; font-weight: 700; margin: 4px 0; }
.stat-sub { font-size: 12px; }
.bad { color: #c0392b; font-weight: 600; }

.list-card { overflow: hidden; }
.list-head { padding: 14px 18px; border-bottom: 1px solid var(--border); }

.search {
  padding: 6px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 13px;
  min-width: 200px;
}
.search:focus { outline: none; border-color: var(--accent); }

.loading-row { display: flex; justify-content: center; padding: 24px 0; }

.user-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.user-table th {
  text-align: left;
  padding: 10px 14px;
  font-weight: 600;
  color: var(--text-2);
  border-bottom: 1px solid var(--border);
  font-size: 12px;
}
.user-table td { padding: 10px 14px; border-bottom: 1px solid var(--border); }
.user-table tr:last-child td { border-bottom: none; }
.user-table .right { text-align: right; }
.user-table tr.muted td { color: var(--text-3); }
.user-table tr.is-me { background: var(--accent-soft); }

.mono { font-variant-numeric: tabular-nums; color: var(--text-2); }
.tiny { font-size: 12px; }

.badge {
  display: inline-block;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 11px;
  background: #eef2f7;
  color: var(--text-2);
}
.badge-admin { background: #e0f2fe; color: #0369a1; }
.badge-superadmin { background: #fef3c7; color: #92400e; }
.badge-me { background: var(--accent); color: #fff; margin-left: 6px; }

.dot {
  display: inline-block;
  width: 7px; height: 7px;
  border-radius: 50%;
  margin-right: 5px;
}
.dot-on { background: #16a34a; }
.dot-off { background: #cbd5e1; }

.actions { display: flex; gap: 6px; justify-content: flex-end; align-items: center; }
.role-select {
  padding: 4px 6px;
  border: 1px solid var(--border);
  border-radius: 6px;
  font-size: 12px;
  background: #fff;
}
.role-select:disabled { opacity: 0.5; cursor: not-allowed; }

.pager {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 18px;
  border-top: 1px solid var(--border);
}
</style>
