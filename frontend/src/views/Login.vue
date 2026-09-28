<template>
  <div class="login-page">
    <div class="login-card card">
      <div class="login-head">
        <div class="mark">◆</div>
        <h1>Enterprise Copilot</h1>
        <p>企业内部 AI 知识管理与智能办公助手</p>
      </div>

      <div class="tabs" role="tablist">
        <button
          :class="['tab', mode === 'login' && 'active']"
          @click="mode = 'login'"
        >
          登录
        </button>
        <button
          :class="['tab', mode === 'register' && 'active']"
          @click="mode = 'register'"
        >
          注册
        </button>
      </div>

      <form @submit.prevent="submit">
        <div v-if="mode === 'register'">
          <label class="field" for="reg-name">用户名</label>
          <input id="reg-name" v-model.trim="username" class="input" placeholder="3-50 位"
                 autocomplete="username" />
          <div class="field"></div>
        </div>

        <label class="field" :for="`${mode}-user`">用户名</label>
        <input :id="`${mode}-user`" v-model.trim="username" class="input" placeholder="请输入用户名"
               autocomplete="username" />

        <label class="field" :for="`${mode}-pass`">密码</label>
        <input :id="`${mode}-pass`" v-model="password" type="password" class="input"
               placeholder="8-64 位，仅字母/数字/符号" autocomplete="current-password" />

        <div v-if="mode === 'register'" class="register-hint">
          注册后可用同一账号管理文档库。
        </div>

        <div v-if="error" class="alert error">{{ error }}</div>

        <button class="btn btn-primary submit" :disabled="busy">
          <span v-if="busy" class="spinner"></span>
          {{ mode === 'login' ? '登 录' : '注 册' }}
        </button>
      </form>
    </div>
    <p class="foot">Enterprise Copilot · FastAPI + Vue</p>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { login, register, fetchMe } from '../api/auth'
import { auth } from '../api/store'

const route = useRoute()
const router = useRouter()

const mode = ref('login')
const username = ref('')
const password = ref('')
const error = ref('')
const busy = ref(false)

async function submit() {
  error.value = ''
  if (!username.value || !password.value) {
    error.value = '请输入用户名和密码'
    return
  }
  busy.value = true
  try {
    if (mode.value === 'login') {
      await login(username.value, password.value)
      // 拉一次 /me 拿用户信息
      try {
        auth.user = await fetchMe()
      } catch {
        /* 拉不到也不阻塞登录 */
      }
      router.push(route.query.redirect || '/documents')
    } else {
      await register(username.value, password.value)
      await login(username.value, password.value)
      router.push('/documents')
    }
  } catch (e) {
    error.value = e.message || '请求失败'
  } finally {
    busy.value = false
  }
}
</script>

<style scoped>
.login-page {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0;
  background:
    radial-gradient(1200px 600px at 50% -10%, rgba(37, 69, 168, 0.06), transparent 60%),
    var(--bg);
}

.login-card {
  width: 400px;
  max-width: 92vw;
  padding: 32px 36px 28px;
  box-shadow: var(--shadow-lg);
}

.login-head {
  text-align: center;
  margin-bottom: 22px;
}
.login-head .mark {
  font-size: 34px;
  color: var(--accent);
  line-height: 1;
}
.login-head h1 {
  margin: 8px 0 2px;
  font-size: 22px;
}
.login-head p {
  margin: 0;
  color: var(--text-3);
  font-size: 13px;
}

.tabs {
  display: flex;
  border-bottom: 1px solid var(--border);
  margin-bottom: 22px;
}
.tab {
  flex: 1;
  padding: 10px 0;
  background: none;
  border: none;
  font: inherit;
  font-weight: 500;
  color: var(--text-2);
  cursor: pointer;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
}
.tab.active {
  color: var(--accent);
  border-bottom-color: var(--accent);
}

.register-hint {
  margin-top: 10px;
  font-size: 12px;
  color: var(--text-3);
}

.submit {
  width: 100%;
  margin-top: 22px;
  height: 42px;
}

.foot {
  margin-top: 22px;
  color: var(--text-3);
  font-size: 12px;
}
</style>