<template>
  <!-- 全局确认/输入对话框。
       ⚠️ 挂在 App.vue 上，全站共用一份 —— 见 api/dialog.js 的说明。 -->
  <div v-if="dialogState.visible" class="modal-mask" @click.self="onCancel">
    <div class="modal">
      <div class="modal-title">{{ dialogState.title }}</div>
      <p v-if="dialogState.message" class="modal-hint">{{ dialogState.message }}</p>

      <input
        v-if="dialogState.mode === 'prompt'"
        ref="inputEl"
        v-model="dialogState.value"
        class="modal-input"
        :placeholder="dialogState.placeholder"
        maxlength="100"
        @keyup.enter="onOk"
        @keyup.esc="onCancel"
      />

      <div v-if="dialogState.error" class="modal-error">{{ dialogState.error }}</div>

      <div class="modal-actions">
        <button class="btn btn-ghost" @click="onCancel">
          {{ dialogState.cancelText }}
        </button>
        <button class="btn btn-primary" @click="onOk">{{ dialogState.okText }}</button>
      </div>
    </div>
  </div>
</template>

<script setup>
import { nextTick, ref, watch } from 'vue'
import { dialogState, resolveDialog } from '../api/dialog'

const inputEl = ref(null)

// 打开输入框时自动聚焦并全选 —— 重命名场景用户多半是要改掉原名
watch(
  () => dialogState.visible,
  async (visible) => {
    if (!visible || dialogState.mode !== 'prompt') return
    await nextTick()
    inputEl.value?.focus()
    inputEl.value?.select()
  },
)

function onOk() {
  resolveDialog(true)
}

function onCancel() {
  resolveDialog(false)
}
</script>

<style scoped>
.modal-mask {
  position: fixed;
  inset: 0;
  background: rgba(15, 23, 42, 0.35);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
  padding: 20px;
}
.modal {
  width: 100%;
  max-width: 420px;
  background: #fff;
  border-radius: 12px;
  padding: 20px 22px;
  box-shadow: 0 12px 40px rgba(15, 23, 42, 0.18);
}
.modal-title {
  font-size: 16px;
  font-weight: 700;
  margin-bottom: 6px;
}
.modal-hint {
  font-size: 13px;
  margin: 0 0 12px;
  line-height: 1.6;
  color: var(--text-2);
  white-space: pre-wrap;
}
.modal-input {
  width: 100%;
  padding: 9px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 14px;
  box-sizing: border-box;
}
.modal-input:focus {
  outline: none;
  border-color: var(--accent);
}
.modal-error {
  margin-top: 8px;
  font-size: 13px;
  color: #c0392b;
}
.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 18px;
}
</style>
