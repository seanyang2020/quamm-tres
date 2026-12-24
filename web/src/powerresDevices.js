/**
 * PowerRes 插线板总览：通道行 → 设备行聚合（与后端 powerres.aggregate_devices 对齐）。
 */

const FAIL_STATES = new Set([
  'fail', 'failed', 'error', 'offline', 'unreachable', 'down', 'off', 'absent',
])

function channelOnlineFromState(state) {
  if (state == null) return false
  const text = String(state).trim().toLowerCase()
  if (!text) return false
  return !FAIL_STATES.has(text)
}

/**
 * 通道是否在线：优先信任后端结论。
 * 1) device_state=absent → 不在线
 * 2) typeof online === 'boolean' → 以它为准
 * 3) channel_health 有值 → 仅 ok 算在线
 * 4) 回退 state；off/absent 归为不在线
 */
function channelOnline(rowOrState) {
  if (rowOrState != null && typeof rowOrState === 'object') {
    const row = rowOrState
    if (String(row.device_state || '').trim().toLowerCase() === 'absent') return false
    if (typeof row.online === 'boolean') return row.online
    const health = row.channel_health != null ? String(row.channel_health).trim() : ''
    if (health) return health === 'ok'
    return channelOnlineFromState(row.state)
  }
  return channelOnlineFromState(rowOrState)
}

function channelFailed(rowOrState) {
  if (rowOrState != null && typeof rowOrState === 'object') {
    const row = rowOrState
    if (String(row.device_state || '').trim().toLowerCase() === 'absent') return false
    if (typeof row.online === 'boolean') return !row.online && !isChannelAbsent(row)
    const health = row.channel_health != null ? String(row.channel_health).trim() : ''
    if (health) return health === 'hub_offline'
    return FAIL_STATES.has(String(row.state || '').trim().toLowerCase())
      && !['off', 'absent'].includes(String(row.state || '').trim().toLowerCase())
  }
  if (rowOrState == null) return false
  const text = String(rowOrState).trim().toLowerCase()
  if (text === 'off' || text === 'absent') return false
  return FAIL_STATES.has(text)
}

function isChannelAbsent(row) {
  if (!row || typeof row !== 'object') return false
  if (String(row.device_state || '').trim().toLowerCase() === 'absent') return true
  if (String(row.channel_health || '').trim() === 'hub_absent') return true
  if (String(row.disabled_reason || '').trim() === 'device_absent') return true
  return false
}

function rowBound(row) {
  if (!row) return false
  if (row.bound && typeof row.bound === 'object') return true
  if (row.bound === true) return true
  return !!(row.bound_device_id || (row.bound && row.bound.device_id))
}

/**
 * @param {Array<object>} items 通道级 inventory 行（可跨节点）
 * @returns {Array<object>} 设备总览行
 */
export function aggregateDevices(items, virtualTarget) {
  const groups = new Map()
  for (const row of items || []) {
    if (!row || typeof row !== 'object') continue
    const nid = String(row.node_id || '').trim()
    const pdev = String(row.power_dev || '').trim()
    if (!nid || !pdev) continue
    const key = nid + '\0' + pdev
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key).push(row)
  }
  const keys = Array.from(groups.keys()).sort()
  const out = []
  for (const key of keys) {
    const rows = groups.get(key).slice().sort((a, b) => {
      const ca = a.channel == null ? Number.POSITIVE_INFINITY : Number(a.channel)
      const cb = b.channel == null ? Number.POSITIVE_INFINITY : Number(b.channel)
      return ca - cb
    })
    const head = rows[0]
    const channels = rows.length
    let onlineN = 0
    let failN = 0
    let absentN = 0
    let boundN = 0
    let location = null
    let driver = null
    let name = null
    let com = null
    let device_state = null
    let error_code = null
    let error = null
    let stale = false
    let stale_since = null
    for (const r of rows) {
      const absent = isChannelAbsent(r)
      if (absent) {
        absentN += 1
        device_state = 'absent'
        if (r.error_code) error_code = r.error_code
        if (r.error) error = r.error
      } else if (channelOnline(r)) {
        onlineN += 1
      } else if (channelFailed(r)) {
        failN += 1
      }
      if (rowBound(r) || virtualTarget?.(r)) boundN += 1
      if (r.stale) {
        stale = true
        if (r.stale_since && (stale_since == null || String(r.stale_since) < String(stale_since))) {
          stale_since = r.stale_since
        }
      }
      if (!location && r.location != null && String(r.location).trim()) {
        location = String(r.location).trim()
      }
      if (!driver && r.driver != null && String(r.driver).trim()) {
        driver = String(r.driver).trim()
      }
      if (!name && r.name != null && String(r.name).trim()) {
        name = String(r.name).trim()
      }
      if (!com && r.com != null && String(r.com).trim()) {
        com = String(r.com).trim()
      }
      if (device_state == null && r.device_state) device_state = r.device_state
      if (error_code == null && r.error_code) error_code = r.error_code
      if (error == null && r.error) error = r.error
    }
    let status = 'unknown'
    if (absentN === channels && channels > 0) status = 'absent'
    else if ((failN || absentN) && onlineN) status = 'partial'
    else if (failN && !absentN) status = 'failed'
    else if (absentN) status = 'partial'
    else if (onlineN === channels && channels > 0) status = 'online'
    else if (onlineN) status = 'partial'
    out.push({
      node_id: head.node_id,
      power_dev: head.power_dev,
      name,
      location,
      driver,
      com,
      channels,
      online_n: onlineN,
      absent_n: absentN,
      online_channels: onlineN,
      failed_channels: failN,
      bound_channels: boundN,
      status,
      stale,
      stale_since,
      device_state,
      error_code,
      error,
      disabled_reason: absentN === channels && channels > 0 ? 'device_absent' : null,
      channel_rows: rows,
    })
  }
  return out
}

/**
 * 按 ID / 名称 / 位置过滤设备总览行。
 * @param {Array<object>} devices
 * @param {string} keyword
 */
export function filterDeviceOverview(devices, keyword) {
  const q = String(keyword || '').trim().toLowerCase()
  if (!q) return devices || []
  return (devices || []).filter((d) => {
    const hay = [
      d.power_dev, d.name, d.location, d.driver, d.com, d.node_id,
    ].map((x) => String(x || '').toLowerCase()).join(' ')
    return hay.includes(q)
  })
}

export { channelOnline, channelFailed, isChannelAbsent }

// 功能上仍区分实体绑定与虚拟接线，避免将 DBG 设备传给实体解绑接口。
export function virtualPowerTargets(resources) {
  const targets = new Map()
  const key = r => JSON.stringify([r.node_id, r.power_dev, String(r.channel)])
  for (const r of resources) {
    if (r.kind !== 'powercom' || !r.node_id || !r.power_dev || r.channel == null) continue
    const name = [r.name, r.device_id].filter(Boolean).join(' · ')
    targets.set(key(r), ['虚拟设备', name, r.state === 'CONFLICT' ? '绑定冲突' : ''].filter(Boolean).join(' · '))
  }
  return row => targets.get(key(row))
}
