/**
 * 设备中心手动绑定 WireLog 串口：选项展示、在租保护与确认请求体。
 * 无 IO，供 App.vue 与单测共用。
 */

export function associationDeviceId(value) {
  if (value == null) return null
  const id = String(value).trim()
  return id || null
}

export function isDeviceLeased(device) {
  if (!device) return false
  if (device.lease_id) return true
  if (device.holder_email) return true
  return String(device.status || '').trim().toLowerCase() === 'occupied'
}

export function associationOwnerText(row) {
  if (row?.owner_type === 'conflict') return '历史冲突 · ' + row.owner_conflicts.join(' / ')
  if (row?.owner_type === 'virtual') return '虚拟设备 · ' + row.owner_device_id
  if (row?.owner_type === 'physical') return '实体设备 · ' + [row.bound_name, row.owner_device_id].filter(Boolean).join(' · ')
  const id = associationDeviceId(row && row.bound_device_id)
  if (!id) return '未绑定'
  const name = row && row.bound_name != null ? String(row.bound_name).trim() : ''
  return name ? (name + ' · ' + id) : id
}

export function associationMatchText(row) {
  if (!row) return '—'
  const parts = []
  if (row.reason) parts.push(String(row.reason))
  if (row.evidence) parts.push(...row.evidence)
  if (row.ips?.length) parts.push('IP ' + row.ips.join(' / '))
  if (row.model) parts.push(row.model)
  for (const nic of row.interfaces || []) {
    if (nic.mac !== row.mac) parts.push(nic.iface + ' ' + nic.mac)
  }
  if (row.mac) parts.push('MAC ' + row.mac)
  if (row.sn) parts.push('SN ' + row.sn)
  if (row.usb) parts.push('USB ' + row.usb)
  return parts.join(' · ') || '—'
}

export function associationAction(row, deviceId) {
  const target = associationDeviceId(deviceId)
  const bound = associationDeviceId(row && row.bound_device_id)
  if (target && bound === target) return 'unbind'
  if (bound) return 'rebind'
  return 'bind'
}

export function associationActionLabel(action) {
  if (action === 'unbind') return '解绑'
  if (action === 'rebind') return '改绑'
  return '绑定'
}

export function associationBlockedReason(row, device) {
  if (isDeviceLeased(device)) return '设备在租，不能改绑'
  if (row?.can_bind === false && row.bound_device_id !== device?.device_id) return '请核实归属及占用状态，必要时使用强制换绑'
  if (row && row.busy) return '串口占用中，不能改绑'
  return ''
}

export function canAssociatePort(row, device) {
  return !associationBlockedReason(row, device)
}

export function associationRiskLines(action, row, device) {
  const lines = [
    '当前归属：' + associationOwnerText(row),
    '匹配依据：' + associationMatchText(row),
  ]
  const name = (device && (device.display_name || device.device_id)) || ''
  if (name) lines.push('目标设备：' + name)
  if (action === 'rebind') lines.push('改绑会把该串口从原设备摘下')
  if (action === 'unbind') lines.push('解绑后本设备将失去此串口')
  const reason = String((row && row.reason) || '')
  if (reason.includes('不一致') || reason.includes('冲突')) {
    lines.push('实测身份可能与目标不一致，请先核实接线')
  }
  return lines
}

export function associationConfirmTitle(action) {
  if (action === 'unbind') return '解绑确认'
  if (action === 'rebind') return '改绑确认'
  return '绑定确认'
}

export function associationConfirmText(action, row, device) {
  const node = (row && (row.node_name || row.node_id)) || ''
  const com = (row && (row.com_name || ('COM' + row.slot))) || ''
  const head = associationActionLabel(action) + ' ' + node + ' · ' + com + '？'
  return head + '\n' + associationRiskLines(action, row, device).join('\n')
}

export function associationBindBody(row, deviceId, unbind) {
  return {
    slot: row.slot,
    expected_com: row.com_name,
    ...(row.revision ? {expected_revision: row.revision} : {}),
    device_id: associationDeviceId(deviceId),
    expected_device_id: associationDeviceId(row && row.bound_device_id),
    expected_usb: row && row.usb != null && String(row.usb).trim() !== '' ? row.usb : null,
    confirm: true,
    unbind: !!unbind,
  }
}

function _rank(row, deviceId) {
  const action = associationAction(row, deviceId)
  if (action === 'unbind') return 0
  if (row.match_level === 'verified') return 1
  if (row.match_level === 'candidate') return 2
  if (row.match_level === 'conflict') return 5
  if (row.match_level === 'unknown') return row.bound_device_id ? 4 : 3
  const reason = String((row && row.reason) || '')
  const target = associationDeviceId(deviceId)
  if (target && reason.includes(target)) return 1
  if (!associationDeviceId(row && row.bound_device_id)) return 2
  return 3
}

export function sortAssociationOptions(items, deviceId) {
  return (items || []).slice().sort((a, b) => {
    const d = _rank(a, deviceId) - _rank(b, deviceId)
    if (d) return d
    const na = String((a && (a.node_name || a.node_id)) || '')
    const nb = String((b && (b.node_name || b.node_id)) || '')
    if (na !== nb) return na.localeCompare(nb, 'zh')
    return Number(a && a.slot || 0) - Number(b && b.slot || 0)
  })
}

export function associationFilters(source) {
  return { nodeId: source?.node_id || '', keyword: '', slot: source?.slot ?? null }
}

export function updateAssociationFilters(filters, changes) {
  return { ...filters, ...changes, slot: null }
}

export function associationNodes(items) {
  const nodes = new Map()
  for (const row of items) {
    const id = row.node_id
    if (!nodes.has(id)) {
      const label = [...new Set([row.node_name, id, row.node_ip, row.node_status].filter(Boolean))].join(' · ')
      nodes.set(id, { id, label, total: 0, available: 0 })
    }
    const node = nodes.get(id)
    node.total++
    if (!row.runtime_busy && (row.can_bind || row.can_force_rebind)) node.available++
  }
  return [...nodes.values()].sort((a, b) => a.label.localeCompare(b.label, 'zh'))
}

export function filterAssociationOptions(items, keyword, nodeId, slot) {
  const kw = String(keyword || '').trim().toLowerCase()
  return (items || []).filter((row) => {
    if (nodeId && row.node_id !== nodeId) return false
    if (slot != null && row.slot !== slot) return false
    if (!kw) return true
    const hay = [
      row.node_ip, row.owner_type, row.owner_device_id, associationOwnerText(row),
      associationMatchText(row), row.node_id, row.node_name, row.slot, row.com_name, row.endpoint,
      row.bound_device_id, row.bound_name, row.mac, row.sn, row.reason, row.usb,
    ].map((x) => (x == null ? '' : String(x))).join('\n').toLowerCase()
    return hay.includes(kw)
  })
}

export function replacementState(rows, deviceId) {
  const owned = rows.filter(r => deviceId && r.bound_device_id === deviceId)
  return {
    required: !!deviceId && (owned.length >= 3 || rows.some(r => r.replace_required)),
    options: owned.filter(r => r.can_force_rebind && !r.runtime_busy),
  }
}

export function forceBindBody(row, deviceId, reason, replacement) {
  if (!row.can_force_rebind || row.runtime_busy || !row.revision || !reason?.trim()) return null
  if (row.replace_required && (!replacement?.revision || replacement.bound_device_id !== deviceId ||
      !replacement.can_force_rebind)) return null
  return {
    slot: row.slot, device_id: deviceId, force: true, confirm: true, reason: reason.trim(),
    expected_revision: row.revision, expected_owner_type: row.owner_type,
    expected_owner_device_id: row.owner_device_id ?? null,
    ...(row.replace_required ? {replace: {node_id: replacement.node_id, slot: replacement.slot,
      expected_revision: replacement.revision}} : {}),
  }
}
