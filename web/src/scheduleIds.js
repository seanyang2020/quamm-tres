// 编号统一显示口径：普通租约 L- + 10 位、设备 dev_ + 10 位（均 12/14 字符）。
// 虚拟设备/租约直接按同等总长度生成：DBG- + 10 位（14 字符）、DL- + 9 位（12 字符），
// 不再依赖截断短编号申请；这里仅对历史长编号保留等宽截断显示。
export const LEASE_ID_WIDTH = 12
export const DEVICE_ID_WIDTH = 14

export function idKind(id) {
  if (!id) return 'device'
  const s = String(id)
  return s.startsWith('DL-') || s.startsWith('L-') ? 'lease' : 'device'
}

export function shortId(id, kind = 'device') {
  if (!id) return ''
  const s = String(id)
  const limit = kind === 'lease' ? LEASE_ID_WIDTH : DEVICE_ID_WIDTH
  if (s.length <= limit) return s
  const prefix = s.startsWith('DL-') ? 'DL-' : s.startsWith('DBG-') ? 'DBG-' : ''
  if (!prefix) return s.slice(0, limit - 1) + '…'
  return prefix + '…' + s.slice(-(limit - prefix.length - 1))
}

// 兼容旧调用：按前缀自动区分类别，空值返回占位符。
export function scheduleId(id) {
  if (!id) return '-'
  return shortId(id, idKind(id))
}

// 未命名设备/虚拟设备统一回退文案，避免直接拿完整 DBG 编号当名称。
export function displayDeviceName(name, deviceId, virtual = false) {
  const n = String(name || '').trim()
  if (!n || (deviceId && n === String(deviceId))) return virtual ? '未命名虚拟设备' : '未命名设备'
  return n
}