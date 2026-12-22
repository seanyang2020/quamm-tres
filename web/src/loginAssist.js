import { appUrl } from './appBase.js'

export function phoneBrowser(ua) {
  return !/Windows/i.test(ua) && /iPhone|iPod|Android.*Mobile/i.test(ua)
}

export const scanPrefix = 'TRES-LOGIN:'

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
