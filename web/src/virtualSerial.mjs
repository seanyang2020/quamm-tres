// Mirror debug_binding.key: the slot and TCP endpoint can change on re-registration.
export function virtualSerialTargets(resources) {
  const targets = new Map()
  const key = (node, com) => JSON.stringify([node, com.trim().toLowerCase()])
  for (const r of resources) {
    if (r.kind !== 'tcp-com' || !r.node_id || !r.key?.trim()) continue
    const warning = r.state === 'CONFLICT' ? '绑定冲突' : r.identity_changed ? '接线待核实' : ''
    targets.set(key(r.node_id, r.key), ['虚拟设备', r.name, r.device_id, warning].filter(Boolean).join(' · '))
  }
  return (row, nodeId) => {
    const node = row?.node_id || nodeId
    const com = row?.com_name || row?.com
    return node && com ? targets.get(key(node, com)) : undefined
  }
}

// Only reclassify pool rows. Active allocations and inactive ports keep their status.
export function serialPoolCounts(bound, pool, target) {
  const virtual = pool.filter(row => target(row)).length
  return { bound: bound.length + virtual, pool: pool.length - virtual }
}
