<template>
  <router-view />
  <!-- 全局确认/输入对话框：替代 window.confirm / window.prompt。
       挂在根组件上，全站共用一份 —— 见 api/dialog.js 的说明。 -->
  <ConfirmDialog />
</template>

<script setup>
// 顶层只需渲染路由视图；布局在视图里由 <AppShell> 组件统一提供
import ConfirmDialog from './components/ConfirmDialog.vue'
</script>