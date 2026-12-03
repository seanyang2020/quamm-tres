/**
 * PowerRes 插线板总览：通道行 → 设备行聚合（与后端 powerres.aggregate_devices 对齐）。
 */

const FAIL_STATES = new Set([
  'fail', 'failed', 'error', 'offline', 'unreachable', 'down',
])

function channelOnline(state) {
  if (state == null) return false
  const text = String(state).trim().toLowerCase()
  if (!text) return false
  return !FAIL_STATES.has(text)
}

function channelFailed(state) {
  if (state == null) return false
  return FAIL_STATES.has(String(state).trim().toLowerCase())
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
export function aggregateDevices(items) {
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
    let boundN = 0
    let location = null
    let driver = null
    let name = null
    let com = null
    for (const r of rows) {
      if (channelOnline(r.state)) onlineN += 1
      if (channelFailed(r.state)) failN += 1
      if (rowBound(r)) boundN += 1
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
    }
    let status = 'unknown'
    if (failN && onlineN) status = 'partial'
    else if (failN) status = 'failed'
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
      online_channels: onlineN,
      failed_channels: failN,
      bound_channels: boundN,
      status,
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
