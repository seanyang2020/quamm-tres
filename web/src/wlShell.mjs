/**
 * COMRes / 虚拟调试设备共用的 TRES 串口 Shell 入口。
 * 打开 shell.html?node_id=&slot=，走 appBase 子路径；探活失败时给出节点 hub 备用地址。
 */
import { appBase, appUrl } from './appBase.js'

export function tcpHostFromRow(row) {
  if (!row) return ''
  if (row.node_ip) return row.node_ip
  const ep = row.endpoint || ''
  const m = String(ep).match(/^tcp:\/\/([^:]+)/i)
  return m ? m[1] : ''
}

/** 与 App.vue 原 COMRes 备用入口一致：节点 advertise_host/ip + /shell?com= */
export function hubShellFallbackUrl(row, node) {
  const host = (node && (node.advertise_host || node.ip))
    || (row && (row.advertise_host || row.node_host || row.host))
    || tcpHostFromRow(row)
    || ''
  if (!host) return ''
  const httpPort = (node && node.http_port)
    || (row && row.node_http_port)
    || 8787
  const q = new URLSearchParams()
  const com = (row && (row.com || row.com_name || row.tty)) || ''
  const baud = (row && row.baud) || ''
  const endpoint = (row && row.endpoint) || ''
  if (com) q.set('com', String(com))
  if (endpoint) q.set('endpoint', String(endpoint))
  if (baud !== '' && baud != null) q.set('baud', String(baud))
  const qs = q.toString()
  return 'http://' + host + ':' + httpPort + '/shell' + (qs ? ('?' + qs) : '')
}

export function buildWlShellQuery({ nodeId, slot, name, tty, baud }) {
  const slotText = String(slot)
  return new URLSearchParams({
    node_id: String(nodeId),
    slot: slotText,
    name: name || String(nodeId),
    tty: tty || '',
    baud: baud == null ? '' : String(baud),
    // 相对 app base；shell.html 自行拼 base，勿带 host
    nl_api: `api/wirelog/nodes/${nodeId}/ports/${slotText}/shell-newline`,
  })
}

export function buildWlShellUrl({ nodeId, slot, name, tty, baud, pathname, origin }) {
  const q = buildWlShellQuery({ nodeId, slot, name, tty, baud })
  const rel = appUrl('shell.html?' + q.toString(), pathname)
  const url = origin ? new URL(rel, origin).href : rel
  return { query: q, rel, url }
}

export function wlShellUnreachableMessage({ url, base, hub }) {
  return [
    'Shell 页探活失败（非 2xx / 网络错误）。',
    '',
    '当前解析 URL：' + url,
    '当前 base：' + base,
    '',
    '备用入口 1（节点控制台 hub）：',
    hub || '（无 advertise_host/http_port，无法拼出）',
    '',
    '备用入口 2：用内网地址直接打开 TRES（不经 cpolar 子路径）。',
    '',
    '仍要打开该 URL 吗？',
  ].join('\n')
}

export function elementWlShellConfirm(ElMessageBox) {
  return async ({ message }) => {
    try {
      await ElMessageBox.confirm(message, '串口 Shell 不可达', {
        type: 'warning',
        confirmButtonText: '仍要打开',
        cancelButtonText: '取消',
        distinguishCancelAndClose: true,
      })
      return true
    } catch {
      return false
    }
  }
}

export async function openWlShellPage({
  url,
  pathname,
  hubUrl = '',
  fetchImpl = globalThis.fetch,
  openImpl = (href, target) => globalThis.window.open(href, target),
  confirmUnreachable,
} = {}) {
  let ok = false
  try {
    const r = await fetchImpl(url, { method: 'HEAD', credentials: 'include' })
    ok = !!(r && r.ok)
  } catch {
    ok = false
  }
  if (!ok) {
    if (typeof confirmUnreachable !== 'function') return { opened: false, url, ok: false }
    const base = appBase(pathname)
    const proceed = await confirmUnreachable({
      url,
      base,
      hub: hubUrl || '',
      message: wlShellUnreachableMessage({ url, base, hub: hubUrl || '' }),
    })
    if (!proceed) return { opened: false, url, ok: false }
  }
  openImpl(url, '_blank')
  return { opened: true, url, ok }
}

/** 虚拟调试设备串口资源 → COMRes openWlShell 行字段 */
export function debugSerialToWlRow(r) {
  if (!r) return null
  const source = r.source && typeof r.source === 'object' ? r.source : {}
  const nodeId = r.node_id || source.node_id || ''
  const slot = r.slot != null && r.slot !== '' ? r.slot : (source.slot != null && source.slot !== '' ? source.slot : null)
  const com = r.com || r.com_name || r.key || ''
  return {
    node_id: nodeId,
    slot,
    com,
    com_name: r.com_name || com,
    tty: r.tty || com,
    baud: r.baud,
    endpoint: r.endpoint || '',
    node_ip: r.node_ip || source.node_ip || '',
    advertise_host: r.advertise_host || '',
    node_host: r.node_host || '',
    host: r.host || '',
    node_http_port: r.node_http_port,
    tcp_port: r.tcp_port != null ? r.tcp_port : source.tcp_port,
  }
}

export function debugSerialOpenError(r) {
  if (!r || (r.kind && r.kind !== 'tcp-com')) return '该串口缺少节点信息'
  const row = debugSerialToWlRow(r)
  if (!row.node_id) return '该串口缺少节点信息'
  if (row.slot == null || row.slot === '') return '该串口缺少槽位信息'
  const n = Number(row.slot)
  if (!Number.isFinite(n) || n < 1) return '该串口缺少槽位信息'
  return ''
}

export async function openDebugSerialShell(r, {
  pathname = globalThis.window?.location?.pathname,
  origin = globalThis.window?.location?.origin,
  warn,
  ...openOpts
} = {}) {
  const err = debugSerialOpenError(r)
  if (err) {
    if (typeof warn === 'function') warn(err)
    return { opened: false, error: err }
  }
  const row = debugSerialToWlRow(r)
  const slot = String(Number(row.slot))
  const { url } = buildWlShellUrl({
    nodeId: row.node_id,
    slot,
    name: row.com || row.com_name || row.node_id,
    tty: row.tty || row.com || '',
    baud: String(row.baud || ''),
    pathname,
    origin,
  })
  const result = await openWlShellPage({
    url,
    pathname,
    hubUrl: hubShellFallbackUrl(row, {
      ip: row.node_ip,
      advertise_host: row.advertise_host,
      http_port: row.node_http_port,
    }),
    ...openOpts,
  })
  return { ...result, row, url }
}
