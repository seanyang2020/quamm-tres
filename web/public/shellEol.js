/**
 * 串口终端行尾归一化（仅影响浏览器渲染，不改后端字节 / 落盘日志）。
 * 页面：shell.html 以 ES module 加载本文件；单测经 web/src/shellEol.js re-export。
 *
 * 权威来源：端侧（deskserialhub 本机端口配置）；TRES 镜像/透传。
 * localStorage 仅为离线缓存。字段与端侧 t1656 对齐：
 *   display_newline: "auto" | "normalize" | "raw"（默认 auto）
 *   enter_newline:   "cr" | "lf" | "crlf"（默认 cr）
 *
 * display_newline=auto 行为对齐旧 convertEol:true：裸 LF→CRLF；裸 CR 保持；CRLF 原样。
 */

export const DISPLAY_MODES = Object.freeze(['auto', 'normalize', 'raw'])
export const ENTER_MODES = Object.freeze(['cr', 'lf', 'crlf'])

export const DEFAULT_PREFS = Object.freeze({
  display_newline: 'auto',
  enter_newline: 'cr',
})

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

/** 从对象解析并校验枚举；兼容旧缓存字段 display / enter。 */
export function parseNewlinePrefs(obj) {
  const fallback = { ...DEFAULT_PREFS }
  if (!obj || typeof obj !== 'object') return fallback
  const d = obj.display_newline != null ? obj.display_newline : obj.display
  const e = obj.enter_newline != null ? obj.enter_newline : obj.enter
  return {
    display_newline: DISPLAY_MODES.includes(d) ? d : 'auto',
    enter_newline: ENTER_MODES.includes(e) ? e : 'cr',
  }
}

export function loadShellEolPrefs(nodeId, slot, store) {
  if (!store || typeof store.getItem !== 'function') return { ...DEFAULT_PREFS }
  try {
    const raw = store.getItem(storageKey(nodeId, slot))
    if (!raw) return { ...DEFAULT_PREFS }
    return parseNewlinePrefs(JSON.parse(raw))
  } catch {
    return { ...DEFAULT_PREFS }
  }
}

export function saveShellEolPrefs(nodeId, slot, prefs, store) {
  if (!store || typeof store.setItem !== 'function') return
  const p = parseNewlinePrefs(prefs)
  store.setItem(storageKey(nodeId, slot), JSON.stringify(p))
}

/**
 * 解析 nl_api query：绝对 URL 原样；以 / 开头走 origin+path（调用方自带挂载前缀）；
 * 否则相对 appBase（与 shell WS 路径同算法）。
 * appUrlFn(path, pathname) → 以 / 结尾的 base + rel。
 */
export function resolveNlApiUrl(nlApi, locationLike, appUrlFn) {
  if (nlApi == null) return ''
  const s = String(nlApi).trim()
  if (!s) return ''
  if (/^https?:\/\//i.test(s)) return s
  const origin = (locationLike && locationLike.origin) || ''
  const pathname = (locationLike && locationLike.pathname) || '/'
  if (s.charAt(0) === '/') return origin + s
  if (typeof appUrlFn === 'function') return origin + appUrlFn(s, pathname)
  return origin + '/' + s.replace(/^\//, '')
}

function withTimeoutSignal(timeoutMs, outerSignal) {
  const ac = new AbortController()
  const ms = timeoutMs == null ? 15000 : timeoutMs
  const timer = setTimeout(() => ac.abort(), ms)
  if (outerSignal) {
    if (outerSignal.aborted) ac.abort()
    else outerSignal.addEventListener('abort', () => ac.abort(), { once: true })
  }
  return {
    signal: ac.signal,
    clear() { clearTimeout(timer) },
  }
}

/**
 * GET 端侧换行配置。失败返回 { ok:false }（404/超时/跨域/非 JSON），不抛错、不带凭据细节。
 */
export async function fetchNewlinePrefs(url, opts = {}) {
  if (!url) return { ok: false, reason: 'no-url' }
  const fetchFn = opts.fetch || globalThis.fetch
  if (typeof fetchFn !== 'function') return { ok: false, reason: 'no-fetch' }
  const to = withTimeoutSignal(opts.timeoutMs, opts.signal)
  try {
    const res = await fetchFn(url, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      credentials: 'same-origin',
      signal: to.signal,
    })
    if (!res.ok) return { ok: false, reason: 'http', status: res.status }
    let body
    try {
      body = await res.json()
    } catch {
      return { ok: false, reason: 'json' }
    }
    return { ok: true, prefs: parseNewlinePrefs(body) }
  } catch {
    return { ok: false, reason: 'network' }
  } finally {
    to.clear()
  }
}

/**
 * PUT 写回端侧。body 仅含 display_newline / enter_newline。
 */
export async function putNewlinePrefs(url, prefs, opts = {}) {
  if (!url) return { ok: false, reason: 'no-url' }
  const fetchFn = opts.fetch || globalThis.fetch
  if (typeof fetchFn !== 'function') return { ok: false, reason: 'no-fetch' }
  const p = parseNewlinePrefs(prefs)
  const to = withTimeoutSignal(opts.timeoutMs, opts.signal)
  try {
    const res = await fetchFn(url, {
      method: 'PUT',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
      },
      credentials: 'same-origin',
      signal: to.signal,
      body: JSON.stringify({
        display_newline: p.display_newline,
        enter_newline: p.enter_newline,
      }),
    })
    if (!res.ok) return { ok: false, reason: 'http', status: res.status }
    return { ok: true, prefs: p }
  } catch {
    return { ok: false, reason: 'network' }
  } finally {
    to.clear()
  }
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
    return flushPendingBareCR('')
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

/** Enter：xterm onData 单独发 '\r' 时，按 enter_newline 映射；其它按键原样。 */
export function mapEnterKey(data, enterNewline) {
  if (data !== '\r') return data
  if (enterNewline === 'lf') return '\n'
  if (enterNewline === 'crlf') return '\r\n'
  return '\r'
}
