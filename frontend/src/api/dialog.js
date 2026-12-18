/**
 * 页面内的确认/输入对话框 —— 替代 `window.confirm` / `window.prompt`。
 *
 * ============= 为什么需要它（真实 bug）=============
 *
 * `window.confirm` / `window.prompt` 在部分浏览器、扩展、嵌入环境下
 * 会被**阻止**：
 *
 *     prompt  被阻止 -> 返回 null
 *     confirm 被阻止 -> 返回 false
 *
 * 而代码通常写成：
 *
 *     if (!confirm('确定删除？')) return     // 被阻止 = 永远 return
 *     const name = prompt('新名称')         // 被阻止 = null，也 return
 *
 * 结果就是**点了按钮完全没有反应**，而且不报错、不提示 ——
 * 用户会以为"功能坏了"，开发者却看不到任何线索。
 *
 * 这是真实发生过的：用户点「新建项目」没反应，
 * 排查发现后端 API 完全正常（直接 POST 返回 201），
 * 问题就在 `window.prompt` 上。
 *
 * 页面内对话框不依赖任何浏览器原生弹窗，行为可预测，
 * 而且能显示校验错误、能自动聚焦、移动端也正常。
 *
 * ============= 怎么用 =============
 *
 *     const ok = await confirmDialog({ title: '删除', message: '…' })
 *     if (!ok) return
 *
 *     const name = await promptDialog({
 *       title: '新建项目',
 *       placeholder: '例如：校园通知',
 *       // 返回非空字符串 = 校验不通过，**对话框不关闭**并把原因显示在框里
 *       validate: (v) => (v.trim() ? '' : '项目名不能为空'),
 *     })
 *     if (name == null) return      // 用户点了取消
 *
 * ⚠️ 全局单例：同一时刻只有一个对话框。
 *    并发调用会先把前一个按"取消"结束掉 —— 否则它的 await
 *    会永远挂在那里（内存泄漏 + 逻辑卡死）。
 */

import { reactive } from 'vue'

export const dialogState = reactive({
  visible: false,
  mode: 'confirm', // confirm | prompt
  title: '',
  message: '',
  value: '',
  placeholder: '',
  okText: '确定',
  cancelText: '取消',
  error: '',
  // 内部字段：当前对话框的 resolve 与校验函数
  _resolve: null,
  _validate: null,
})

/** 结束当前对话框（按取消）。用于"已有对话框时"的兜底。 */
function settlePrevious() {
  const resolve = dialogState._resolve
  if (!resolve) return
  const wasPrompt = dialogState.mode === 'prompt'
  dialogState._resolve = null
  dialogState._validate = null
  resolve(wasPrompt ? null : false)
}

function open(options) {
  return new Promise((resolve) => {
    settlePrevious()
    Object.assign(dialogState, {
      visible: true,
      mode: options.mode || 'confirm',
      title: options.title || '',
      message: options.message || '',
      value: options.value ?? '',
      placeholder: options.placeholder || '',
      okText: options.okText || '确定',
      cancelText: options.cancelText || '取消',
      error: '',
      _resolve: resolve,
      _validate: options.validate || null,
    })
  })
}

/** 确认框：返回 true / false。 */
export function confirmDialog(options) {
  return open({ ...options, mode: 'confirm' })
}

/**
 * 输入框：返回 trim 后的字符串；用户取消返回 null。
 *
 * ⚠️ 校验失败时**不关闭对话框**，把原因显示在框里 ——
 *    这样用户能看到自己输入的内容并改正，而不是被清空重来。
 */
export async function promptDialog(options) {
  const result = await open({ ...options, mode: 'prompt' })
  return result == null ? null : String(result).trim()
}

/**
 * 用户点了「确定」。校验通过才关闭并 resolve。
 *
 * ⚠️ 这是**唯一**的关闭路径之一（另一个是取消）——
 *    集中在这里，才不会出现"某个调用方忘了校验"。
 */
export function resolveDialog(ok) {
  const resolve = dialogState._resolve
  if (!resolve) return

  const isPrompt = dialogState.mode === 'prompt'

  if (!ok) {
    dialogState.visible = false
    dialogState._resolve = null
    dialogState._validate = null
    resolve(isPrompt ? null : false)
    return
  }

  if (isPrompt && dialogState._validate) {
    const message = dialogState._validate(dialogState.value)
    if (message) {
      // 校验不通过：**不关闭**，只把错误显示出来
      dialogState.error = message
      return
    }
  }

  const value = isPrompt ? dialogState.value : true
  dialogState.visible = false
  dialogState._resolve = null
  dialogState._validate = null
  resolve(value)
}
