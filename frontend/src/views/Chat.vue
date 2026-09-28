<template>
  <AppShell>
    <div class="chat-wrap">
      <div class="chat-head">
        <h1>智能问答</h1>
        <p class="muted">基于文档库的 RAG 问答</p>
      </div>

      <div class="placeholder card">
        <div class="icon">💬</div>
        <div class="title">问答功能即将上线</div>
        <p class="desc">
          对话接口属于 Sprint 3（RAG 问答）的后端工作，目前尚未实现。
          文档库已能完成「上传 → 解析 → 切分 → 向量化 → 入库」，
          待后端补上检索与生成接口后，这里将支持基于文档的智能问答。
        </p>
        <div class="steps">
          <div class="step"><span>1</span>文档入库</div>
          <div class="arrow">→</div>
          <div class="step"><span>2</span>语义检索</div>
          <div class="arrow">→</div>
          <div class="step"><span>3</span>生成回答</div>
        </div>
        <router-link to="/documents" class="btn btn-primary">返回文档库</router-link>
      </div>
    </div>
  </AppShell>
</template>

<script setup>
import AppShell from '../components/AppShell.vue'
</script>

<style scoped>
.chat-wrap { max-width: 820px; margin: 0 auto; }
.chat-head { margin-bottom: 24px; }
.chat-head h1 { margin: 0; font-size: 24px; }
.chat-head p { margin: 4px 0 0; }

.placeholder {
  padding: 72px 32px;
  text-align: center;
}
.placeholder .icon { font-size: 46px; }
.placeholder .title { font-size: 19px; font-weight: 600; margin: 14px 0 8px; }
.placeholder .desc {
  color: var(--text-2);
  max-width: 480px;
  margin: 0 auto 28px;
  line-height: 1.7;
}
.steps {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 14px;
  margin-bottom: 32px;
}
.step {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--text-2);
}
.step span {
  width: 26px;
  height: 26px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
  font-size: 13px;
}
.arrow { color: var(--text-3); }
</style>