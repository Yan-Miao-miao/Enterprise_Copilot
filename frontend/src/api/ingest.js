import { request } from './client'
import { projects } from './store'

/**
 * 从网址导入一条通知（正文 + 可选附件）。
 *
 * ⚠️ 返回的是**数组**：一条校园通知常常是「正文 + 3 个附件」，
 *    它们各自是独立的一份资料（各自解析、各自被检索）。
 *    **第一条一定是正文**，后面是附件。
 *
 * 后端可能返回的错误（前端要区别对待）：
 *    UNSAFE_URL (400)  地址不安全（内网/非 http）—— 用户自己改地址
 *    FETCH_ERROR (502) 对方站点抓不到 —— 稍后重试或换链接
 *    422/400           抽不到正文 —— 建议改用文件方式导入
 */
export async function importFromUrl(url, { includeAttachments = true } = {}) {
  return request('/documents/from-url', {
    method: 'POST',
    body: {
      url,
      include_attachments: includeAttachments,
      ...(projects.currentId != null ? { project_id: projects.currentId } : {}),
    },
  })
}
