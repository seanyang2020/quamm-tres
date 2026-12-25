import { appUrl } from './appBase.js'

export function phoneBrowser(ua) {
  return !/Windows/i.test(ua) && /iPhone|iPod|Android.*(?:Mobile|MicroMessenger)/i.test(ua)
}

const legacyPrefix = 'TRES-LOGIN:'
const validScan = /^[a-zA-Z0-9_-]{43}$/

// 只传扫码随机值，片段不会随页面请求发送给反向代理。
export function scanLink(scan, page = location.href) {
  const url = new URL(page)
  url.pathname = appUrl('', url.pathname)
  url.search = '?assist=1'
  url.hash = 'scan=' + scan
  return url.href
}

// 内置扫一扫只向当前 TRES 提交识别出的随机值，不跟随二维码中的网址。
export function scanValue(text) {
  let value
  if (text.startsWith(legacyPrefix)) {
    value = text.slice(legacyPrefix.length)
  } else {
    let url
    try { url = new URL(text) } catch { return null }
    if (!['http:', 'https:'].includes(url.protocol) || url.searchParams.get('assist') !== '1') return null
    value = new URLSearchParams(url.hash.slice(1)).get('scan')
  }
  return value && validScan.test(value) ? value : null
}

export async function assist(path, data) {
  const res = await fetch(appUrl('api/auth/assist/' + path, location.pathname), {
    method: data ? 'POST' : 'GET',
    headers: { 'Content-Type': 'application/json', 'X-TRES-Assist': '1' },
    body: data ? JSON.stringify(data) : undefined,
    cache: 'no-store',
  })
  const result = await res.json().catch(() => null)
  if (!res.ok || !result) {
    const error = new Error(typeof result?.detail === 'string' ? result.detail : '请求失败，请重试')
    error.status = res.status
    throw error
  }
  return result
}

// Preserve the native input and caret while an IME is composing. Codes are strings.
export function loginDigits(raw) {
  return raw.replace(/[０-９]/g, d => String(d.charCodeAt(0) - 0xff10))
    .replace(/[\s-]/g, '')
}
