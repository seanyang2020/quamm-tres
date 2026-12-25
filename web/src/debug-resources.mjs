export function nodeOptions(resources) {
  const nodes = new Map()
  for (const r of resources) {
    if (!nodes.has(r.node_id)) nodes.set(r.node_id, {
      id: r.node_id, name: [r.node_name || r.node_id, r.node_ip].filter(Boolean).join(' · '),
      serial: 0, power: 0,
    })
    nodes.get(r.node_id)[r.kind === 'powercom' ? 'power' : 'serial']++
  }
  return [...nodes.values()]
}

export function resourceLabel(r) {
  const node = r.node_name || r.node_id
  if (r.kind !== 'powercom') return [node, r.key].filter(Boolean).join(' · ')
  // Older saved channels may only have the canonical controller:CHn key.
  const key = r.key || (r.power_dev && r.channel != null
    ? r.power_dev + ':CH' + r.channel : r.power_dev || r.resource_id)
  return [node, r.com, key].filter(Boolean).join(' · ')
}

export function sections(resources, nodes, search) {
  const groups = new Map()
  for (const id of nodes) {
    for (const r of resources) {
      if (r.node_id !== id) continue
      const group = r.kind === 'powercom' ? ['PowerCom', r.power_dev, r.com].filter(Boolean).join(' · ') : '串口'
      const title = nodes.length === 1 ? group : [r.node_name || id, r.node_ip, group].filter(Boolean).join(' · ')
      if (![title, r.key, r.label, r.endpoint].join(' ').toLowerCase().includes(search.trim().toLowerCase())) continue
      const key = JSON.stringify([id, group])
      if (!groups.has(key)) groups.set(key, { key, title, rows: [] })
      groups.get(key).rows.push(r)
    }
  }
  return [...groups.values()]
}

export function shareFields(share) {
  const share_scope = share?.share_scope || 'shared'
  const restricted = share_scope === 'restricted'
  return {
    share_scope,
    allowed_emails: restricted ? [...(share?.allowed_emails || [])] : [],
    allowed_agent_labels: restricted ? [...(share?.allowed_agent_labels || [])] : [],
  }
}

export function shareScopeText(scope) {
  if (scope === 'private') return '个人独享'
  if (scope === 'restricted') return '指定名单'
  return '公共'
}

export function creationPayload(rows, notes, readOnly, request_id, share) {
  const labels = {}, roles = {}
  for (const r of rows) {
    const id = r.resource_id
    if (notes[id]?.trim()) labels[id] = notes[id].trim()
    if (r.kind === 'powercom' && readOnly[id]) roles[id] = 'board_id'
  }
  const payload = { resource_ids: rows.map(r => r.resource_id), labels, roles, request_id, minutes: 30 }
  if (share) Object.assign(payload, shareFields(share))
  return payload
}

export function claimInstruction({ device_id, claim_code, expires_at, targeted, shared }) {
  const account = targeted ? '指定账号的 ' : ''
  const retention = shared
    ? '本次仅借用设备，请使用自己的 TRES 凭据，不要转发此一次性邀请。'
    : `保留设备配置可另调 res_debug_device_renew(device_id="${device_id}", extra_minutes=4320)。`
  return `请用${account}quamm-tres 在 ${expires_at} 前调用 res_debug_claim(device_id="${device_id}", claim_code="${claim_code}", agent_info="<实际 Agent 名称和版本>")，将 agent_info 替换为你的真实信息。按返回间隔 res_heartbeat，需要时 res_renew，结束后 res_release。${retention}`
}

export function idleTcpTarget(rows, conflict) {
  if (conflict?.force_allowed !== true || conflict.busy_reason !== 'tcp_idle') return
  return rows.find(r => r.kind === 'tcp-com' && r.resource_id === conflict.resource_id &&
    r.node_id === conflict.node_id && r.key === conflict.key)
}

export const STATE_TEXT = { IDLE: '未占用', RESERVED: '等待接入', GRANTED: '使用中', RELEASING: '释放中', CONFLICT: '历史绑定冲突', IDENTITY_CHANGED: '接线待确认' }
export const MAX_POWER = 3
export const MAX_RESOURCES = 19

export function sameResource(a, b) {
  return !!a && !!b && (a.resource_id === b.resource_id || (a.reuse_key && a.reuse_key === b.reuse_key))
}

export function parseCatalog(data) {
  const legacy = Array.isArray(data?.resources) ? data.resources : []
  const unique = Array.isArray(data?.available_resources) || Array.isArray(data?.bound_resources)
  return {
    unique,
    available: Array.isArray(data?.available_resources) ? data.available_resources : legacy,
    bound: Array.isArray(data?.bound_resources) ? data.bound_resources : [],
    cards: Array.isArray(data?.cards) ? data.cards : [],
  }
}

export function lookupPool(available, bound) {
  const rows = []
  const seen = new Set()
  for (const r of [...available, ...bound]) {
    if (!r?.resource_id || seen.has(r.resource_id)) continue
    seen.add(r.resource_id)
    rows.push(r)
  }
  return rows
}

export function locateBoundCard(cards, bound) {
  if (!bound?.device_id) return null
  return (cards || []).find(c => !c.masked && c.device_id === bound.device_id) || null
}

export function bindingHint(bound, cards) {
  const card = locateBoundCard(cards, bound)
  if (card) return '已绑定到 ' + card.name
  if (bound?.name) return '已绑定到 ' + bound.name
  if (bound?.device_id) return '已绑定到 ' + bound.device_id
  if (bound?.state) return '已绑定虚拟设备（' + (STATE_TEXT[bound.state] || bound.state) + '），当前无权查看'
  return '已绑定虚拟设备，当前无权查看'
}

export function canReuseCard(card, available, bound, unique = false) {
  const channels = [...(card.serial_channels || []), ...(card.power_channels || [])]
  if (!channels.length) return false
  if (unique || bound.length) {
    return channels.every(ch =>
      bound.some(b => b.state !== "CONFLICT" && b.online !== false && !b.identity_changed && sameResource(b, ch) && (!b.device_id || b.device_id === card.device_id)) ||
      available.some(r => sameResource(r, ch)))
  }
  return channels.every(ch => available.some(r => sameResource(r, ch)))
}

export function liveChannel(channel, pool) {
  return pool.find(r => sameResource(r, channel))
}

export function canEditBinding(card, admin) {
  return !!card && card.state === 'IDLE' && !card.masked && !card.shared &&
    (card.owns_device || admin) && !!card.device_expires_at
}

function samePowerStrip(a, b) {
  const controller = r => r.power_dev || r.key?.replace(/:CH\d+$/i, '')
  return a.kind === 'powercom' && b.kind === 'powercom' && a.node_id === b.node_id &&
    !!controller(a) && controller(a) === controller(b)
}

export function otherBoundPower(channels, bound, deviceId) {
  return bound.filter(r => r.device_id !== deviceId &&
    channels.some(c => samePowerStrip(c, r)) &&
    !channels.some(c => sameResource(c, r) || (samePowerStrip(c, r) && c.key && c.key === r.key)))
}

export function editPool(channels = [], available = []) {
  const nearby = [], rest = []
  for (const r of available) {
    const sameStrip = channels.some(c => samePowerStrip(c, r))
    if (sameStrip) nearby.push(r)
    else rest.push(r)
  }
  return lookupPool(channels, [...nearby, ...rest])
}

export function filterEditPool(pool, kind, search) {
  const query = search.trim().toLowerCase()
  return pool.filter(r => (!kind || r.kind === kind) &&
    [resourceLabel(r), r.node_ip, r.label, r.endpoint].join(' ').toLowerCase().includes(query))
}

export function idsChanged(before, after) {
  const a = [...before].sort()
  const b = [...after].sort()
  return a.length !== b.length || a.some((id, i) => id !== b[i])
}

export function powerCount(rows) {
  return rows.filter(r => r.kind === 'powercom').length
}

export function resourceLocked(row, selected, selectedIds) {
  if (selectedIds.includes(row.resource_id)) return false
  return selected.length >= MAX_RESOURCES || (row.kind === 'powercom' && powerCount(selected) >= MAX_POWER)
}

export function rolesFor(rows, board = {}) {
  const roles = {}
  for (const r of rows) {
    if (r.kind === 'powercom' && board[r.resource_id] === false && r.role === 'board_id') {
      roles[r.resource_id] = 'custom'
    } else if (r.kind === 'powercom' && (board[r.resource_id] || r.role === 'board_id' || r.access === 'read_only')) {
      roles[r.resource_id] = 'board_id'
    } else if (r.role) {
      roles[r.resource_id] = r.role
    }
  }
  return roles
}

export function labelsFor(ids, notes) {
  return Object.fromEntries(ids.map(id => [id, (notes[id] || '').trim()]))
}

export function deviceEditPayload(deviceId, fields, binding) {
  const changes = {
    name: fields.name,
    purpose: fields.purpose,
    product: fields.product,
    instructions: fields.instructions,
    labels: fields.labels,
  }
  if (fields.share_scope) Object.assign(changes, shareFields(fields))
  const payload = { device_id: deviceId, changes }
  if (binding) {
    changes.resource_ids = binding.resource_ids
    changes.roles = binding.roles || {}
    payload.resource_ids = binding.resource_ids
    payload.roles = binding.roles || {}
    payload.confirm = true
  }
  return payload
}

export function conflictBindingHint(detail, bound, cards) {
  if (!detail || typeof detail !== 'object') return ''
  const row = bound.find(b => b.resource_id === detail.resource_id) ||
    bound.find(b => detail.key && b.key === detail.key && b.node_id === detail.node_id)
  if (row) return bindingHint(row, cards)
  if (detail.device_id || detail.bound_device_id || detail.name) {
    return bindingHint({
      device_id: detail.device_id || detail.bound_device_id,
      name: detail.name || detail.device_name,
      state: detail.state,
    }, cards)
  }
  return ''
}

export function leaseOriginText(origin) {
  const o = String(origin || '').trim().toLowerCase()
  if (o === 'web' || o === 'web_admin') return 'Web'
  if (o === 'agent') return 'Agent'
  if (o === 'node') return '端侧'
  if (o === 'invite') return '邀请'
  return o || '—'
}

function channelRows(row) {
  return [...(row?.serial_channels || row?.coms || []), ...(row?.power_channels || row?.powercom || [])]
}

export function debugLeaseNodeSummary(row) {
  const seen = []
  for (const r of channelRows(row)) {
    const text = [r.node_name || r.node_id, r.node_ip].filter(Boolean).join(' · ')
    if (text && !seen.includes(text)) seen.push(text)
  }
  return seen.join('；') || '—'
}

export function debugLeaseChannelSummary(row) {
  const serial = (row?.serial_channels || row?.coms || []).map((r) => {
    const com = r.com || r.key || (r.slot != null ? 'slot' + r.slot : '')
    return [r.node_name || r.node_id, com].filter(Boolean).join(' ')
  })
  const power = (row?.power_channels || row?.powercom || []).map((r) => {
    const ch = r.channel != null ? ' CH' + r.channel : ''
    return [r.node_name || r.node_id, (r.power_dev || r.key || '') + ch].filter(Boolean).join(' ')
  })
  return [...serial, ...power].filter(Boolean).join('；') || '—'
}

export function debugLeaseActionLabel(row, retry = false) {
  if (retry || row?.state === 'RELEASING') return '重试释放'
  if (row?.state === 'RESERVED') return '释放预留'
  return '强制回收'
}

export function debugLeaseConfirmText(row, { retry = false } = {}) {
  const reserved = row?.state === 'RESERVED'
  const action = debugLeaseActionLabel(row, retry)
  const hint = retry
    ? '仅向该租约重发释放请求。端侧未确认时会继续保护资源。'
    : reserved
      ? '将取消该预留并通知端侧释放保护，资源随后可再次分配。'
      : '将强制回收该租约并通知端侧释放保护。'
  return [
    hint,
    '设备：' + (row?.display_name || row?.name || '—'),
    '设备 ID：' + (row?.device_id || '—'),
    '节点：' + debugLeaseNodeSummary(row),
    '资源：' + debugLeaseChannelSummary(row),
    '租约：' + (row?.lease_id || '—'),
    '状态：' + (row?.state || '—'),
    '来源：' + leaseOriginText(row?.origin) + (row?.origin ? ' (' + row.origin + ')' : ''),
    '请填写' + action + '原因',
  ].join('\n')
}
