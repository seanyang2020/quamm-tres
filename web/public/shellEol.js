/**
 * 串口终端行尾归一化（仅影响浏览器渲染，不改后端字节 / 落盘日志）。
 * 页面：shell.html 以 ES module 加载本文件；单测经 web/src/shellEol.js re-export。
 *
 * display 模式：
 *   auto      — 裸 LF→CRLF；裸 CR 保持；CRLF 原样（对齐旧 convertEol:true）
 *   normalize — CR / LF / CRLF 一律→CRLF
 *   raw       — 完全透传
 *
 * enter 模式（仅映射 onData 收到的单独 '\r'）：
 *   cr / lf / crlf
 */

export const DISPLAY_MODES = Object.freeze(['auto', 'normalize', 'raw'])
export const ENTER_MODES = Object.freeze(['cr', 'lf', 'crlf'])

export const DISPLAY_LABELS = Object.freeze({
  auto: '自动',
  normalize: '全归一',
  raw: '原样',
})

export const ENTER_LABELS = Object.freeze({
  cr: 'CR',
  lf: 'LF',
  crlf: 'CRLF',
})

export function storageKey(nodeId, slot) {
  return 'tres-shell-eol:' + String(nodeId) + ':' + String(slot)
}

export function loadShellEolPrefs(nodeId, slot, store) {
  const fallback = { display: 'auto', enter: 'cr' }
  if (!store || typeof store.getItem !== 'function') return { ...fallback }
  try {
    const raw = store.getItem(storageKey(nodeId, slot))
    if (!raw) return { ...fallback }
    const obj = JSON.parse(raw)
    const display = DISPLAY_MODES.includes(obj.display) ? obj.display : 'auto'
    const enter = ENTER_MODES.includes(obj.enter) ? obj.enter : 'cr'
    return { display, enter }
  } catch {
    return { ...fallback }
  }
}

export function saveShellEolPrefs(nodeId, slot, prefs, store) {
  if (!store || typeof store.setItem !== 'function') return
  const display = DISPLAY_MODES.includes(prefs.display) ? prefs.display : 'auto'
  const enter = ENTER_MODES.includes(prefs.enter) ? prefs.enter : 'cr'
  store.setItem(storageKey(nodeId, slot), JSON.stringify({ display, enter }))
}

/**
 * 流式显示行尾归一化器。记住上一块末尾的裸 CR，以便正确拼接跨 chunk 的 CRLF。
 */
export function createDisplayEolNormalizer(initialMode = 'auto') {
  let mode = DISPLAY_MODES.includes(initialMode) ? initialMode : 'auto'
  let pendingCR = false

  function setMode(next) {
    if (!DISPLAY_MODES.includes(next)) return
    // pending CR 保留，下一块到达时按新模式解释（即时生效）
    mode = next
  }

  function reset() {
    pendingCR = false
  }

  function flushPendingBareCR(out) {
    if (!pendingCR) return out
    pendingCR = false
    if (mode === 'raw') return out + '\r'
    if (mode === 'normalize') return out + '\r\n'
    // auto：裸 CR 保持
    return out + '\r'
  }

  function push(chunk) {
    const s = chunk == null ? '' : String(chunk)
    if (mode === 'raw') {
      let out = ''
      if (pendingCR) {
        out += '\r'
        pendingCR = false
      }
      return out + s
    }

    let out = ''
    let i = 0

    if (pendingCR) {
      if (s.length > 0 && s.charAt(0) === '\n') {
        out += '\r\n'
        pendingCR = false
        i = 1
      } else {
        out = flushPendingBareCR(out)
      }
    }

    for (; i < s.length; i++) {
      const c = s.charAt(i)
      if (c === '\r') {
        if (i + 1 < s.length && s.charAt(i + 1) === '\n') {
          out += '\r\n'
          i++
        } else if (i + 1 === s.length) {
          pendingCR = true
        } else if (mode === 'normalize') {
          out += '\r\n'
        } else {
          // auto：裸 CR 保持（进度条）
          out += '\r'
        }
      } else if (c === '\n') {
        out += '\r\n'
      } else {
        out += c
      }
    }
    return out
  }

  /** 结束流时冲掉挂起的 CR（一般页面关闭前可选调用） */
  function flush() {
    const out = flushPendingBareCR('')
    return out
  }

  return {
    push,
    flush,
    reset,
    setMode,
    getMode() { return mode },
    hasPendingCR() { return pendingCR },
  }
}

/** Enter：xterm onData 单独发 '\r' 时，按回车发送模式映射；其它按键原样。 */
export function mapEnterKey(data, enterMode) {
  if (data !== '\r') return data
  if (enterMode === 'lf') return '\n'
  if (enterMode === 'crlf') return '\r\n'
  return '\r'
}
