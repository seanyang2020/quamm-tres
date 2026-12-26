export function capStatusTagType(item) {
  const reasons = (item && item.status_reasons) || []
  if (reasons.includes('NO_BINDING')) return 'warning'
  const st = item && item.status
  if (st === 'available' || st === 'ready') return 'success'
  if (st === 'degraded') return 'warning'
  return 'info'
}

export function capStatusLabel(item) {
  if (!item) return '—'
  if (item.status_label) return item.status_label
  const reasons = item.status_reasons || []
  if (reasons.includes('NO_BINDING')) return 'NO_BINDING'
  if (reasons.includes('DISABLED')) return 'disabled'
  return item.status || reasons[0] || '—'
}
