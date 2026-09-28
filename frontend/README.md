# Enterprise Copilot — 前端

Vue 3 + Vite，对接 FastAPI 后端。当前版本实现了**登录/注册**与**文档管理**
（上传、列表、状态轮询、删除、重试）两个完整功能；「智能问答」页是 Sprint 3
（RAG 问答后端）的占位，后端补上检索接口后接入。

## 运行

需要后端在 `127.0.0.1:8000` 运行。前端在 `frontend/` 下：

```bash
cd frontend
npm install          # 首次
npm run dev          # 默认 http://localhost:5173
```

`vite.config.js` 已把 `/api` 代理到 `http://127.0.0.1:8000`，开发时无需关心跨域。
生产部署时由 nginx 做同样的反向代理。

## 目录结构

```
src/
├── api/
│   ├── client.js      # fetch 封装：自动带 token、401 自动刷新重试、错误归一
│   ├── auth.js        # 登录 / 注册 / 当前用户
│   ├── documents.js   # 文档 CRUD
│   └── store.js       # 极简用户状态（Vue reactive，暂未引入 Pinia）
├── components/
│   ├── AppShell.vue   # 顶栏 + 导航 + 退出
│   ├── UploadPanel.vue
│   └── DocumentList.vue
├── views/
│   ├── Login.vue
│   ├── Documents.vue
│   └── Chat.vue       # Sprint 3 占位
└── router/index.js
```

## 设计约定

- 登录态：`access_token` / `refresh_token` 存 `localStorage`；`client.js` 会在
  401 时用 refresh 换新 access token 后自动重试一次，失败则跳登录。
- 文档列表对 `pending / parsing / embedding` 状态每 2.5s 轮询刷新。
- 文件大小、扩展名白名单由后端校验，前端只做拖拽/选择与提示。