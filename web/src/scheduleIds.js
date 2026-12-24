// 普通租约 L- + 10 位、设备 dev_ + 10 位。仅缩短调度表中的虚拟编号。
export function scheduleId(id) {
  if (!id) return '-'
  const prefix = id.startsWith('DL-') ? 'DL-' : id.startsWith('DBG-') ? 'DBG-' : ''
  const limit = prefix === 'DL-' ? 12 : 14
  if (!prefix || id.length <= limit) return id
  return prefix + '…' + id.slice(-(limit - prefix.length - 1))
}
