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

export function creationPayload(rows, notes, readOnly, request_id) {
  const labels = {}, roles = {}
  for (const r of rows) {
    const id = r.resource_id
    if (notes[id]?.trim()) labels[id] = notes[id].trim()
    if (r.kind === 'powercom' && readOnly[id]) roles[id] = 'board_id'
  }
  return { resource_ids: rows.map(r => r.resource_id), labels, roles, request_id, minutes: 30 }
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
