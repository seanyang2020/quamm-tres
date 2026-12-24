/**
 * 远程诊断 v1 浏览器客户端。
 * 所有网络与时钟由调用方注入；本模块不打开串口、不发探测、不改租约。
 */

export const DIAG_PREFIX = '/api/diagnostics'
export const QUEUE_TTL_SECONDS = 120
export const TRACE_TTL_SECONDS = 600
export const TRACE_TTL_MAX_SECONDS = 1800
export const MISSING_TEXT = '未采到'
export const OLD_CLIENT_TEXT = '需升级'

export const SESSION_MODES = ['snapshot', 'trace']
export const SESSION_STATES = [
  'queued', 'claimed', 'collecting', 'completed',
  'rejected', 'revoked', 'expired', 'failed',
]
export const TERMINAL_STATES = ['completed', 'rejected', 'revoked', 'expired', 'failed']

export const SNAPSHOT_PORT_FIELDS = [
  'com', 'selected', 'online', 'tcp', 'identity_state', 'skip_reason', 'binding',
]
export const BINDING_FIELDS = ['device_id', 'state', 'wiring_generation', 'generation']
export const EVENT_FIELDS = [
  'session_id', 'boot_id', 'seq', 'ts_utc', 'com', 'stage', 'result', 'reason_code',
]
export const SESSION_VIEW_FIELDS = [
  'session_id', 'state', 'expires_at', 'node_id', 'ports', 'mode', 'reason', 'ticket_ref',
  'collected_at', 'center_collected_at', 'reject_reason', 'site', 'edition', 'boot_id',
  'operator', 'wiring_generation', 'snapshot', 'center', 'events',
]
export const START_FIELDS = ['node_id', 'ports', 'mode', 'reason', 'ticket_ref', 'ttl']

const FORBIDDEN_KEY = /token|secret|password|cookie|credential|authorization|command|shell|argv|environ|raw|payload|serial_(data|text|raw)|rx_bytes|tx_bytes|filepath|file_path|content|log_line|script|eval|^url$|node_token|private_key/i
const ISO_UTC = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/
const COM_NAME = /^COM\d+$/i

export const STATE_TEXT = {
  queued: '排队',
  claimed: '已领取',
  collecting: '采集中',
  completed: '完成',
  rejected: '拒绝',
  revoked: '撤销',
  expired: '超时',
  failed: '失败',
}

export const MODE_TEXT = { snapshot: '只读快照', trace: '实时跟踪' }

function isObject(value) {
  return value != null && typeof value === 'object' && !Array.isArray(value)
}

export function utcIso(value) {
  if (value == null || value === '') return null
  const text = String(value)
  if (ISO_UTC.test(text)) return text
  const ms = Date.parse(text)
  if (!Number.isFinite(ms)) return null
  return new Date(ms).toISOString().replace(/\.\d{3}Z$/, (m) => m)
}

export function missingValue(value) {
  return value == null || value === '' ? null : value
}

export function displayValue(value) {
  if (value == null || value === '') return MISSING_TEXT
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (isObject(value)) {
    const parts = BINDING_FIELDS.map((k) => value[k]).filter((v) => v != null && v !== '')
    return parts.length ? parts.join(' · ') : MISSING_TEXT
  }
  return String(value)
}

export function normalizeCom(value) {
  if (value == null) return null
  const text = String(value).trim().toUpperCase()
  return COM_NAME.test(text) ? text : (text || null)
}

export function portCom(port) {
  if (port == null) return null
  if (typeof port === 'string' || typeof port === 'number') return normalizeCom(port)
  return normalizeCom(port.com || port.com_name || port.key || port.tty)
}

export function listPortNames(ports) {
  const names = []
  for (const port of ports || []) {
    const com = portCom(port)
    if (com && !names.includes(com)) names.push(com)
  }
  return names
}

export function hasDiagV1(capabilities) {
  if (capabilities == null) return false
  if (Array.isArray(capabilities)) return capabilities.includes('diag_v1')
  if (typeof capabilities === 'string') return capabilities === 'diag_v1'
  if (capabilities.diag_v1 === true) return true
  if (Array.isArray(capabilities.capabilities) && capabilities.capabilities.includes('diag_v1')) return true
  if (Array.isArray(capabilities.features) && capabilities.features.includes('diag_v1')) return true
  return false
}

export function capabilityStatus(capabilities) {
  if (capabilities == null) return 'unknown'
  if (hasDiagV1(capabilities)) return 'ready'
  if (Array.isArray(capabilities) || isObject(capabilities) || typeof capabilities === 'string') return 'upgrade'
  return 'unknown'
}

export function canStartDiagnostics(capabilities) {
  return capabilityStatus(capabilities) === 'ready'
}

export function normalizeMode(mode) {
  return SESSION_MODES.includes(mode) ? mode : null
}

export function normalizeTtl(mode, ttl) {
  const resolved = normalizeMode(mode) || 'snapshot'
  const fallback = resolved === 'trace' ? TRACE_TTL_SECONDS : QUEUE_TTL_SECONDS
  const max = resolved === 'trace' ? TRACE_TTL_MAX_SECONDS : QUEUE_TTL_SECONDS
  const n = Number(ttl)
  if (!Number.isFinite(n) || n <= 0) return fallback
  return Math.min(Math.floor(n), max)
}

export function createSessionPayload({ nodeId, node_id, ports, mode, reason, ticketRef, ticket_ref, ttl }) {
  const resolvedMode = normalizeMode(mode)
  if (!resolvedMode) throw new Error('会话模式无效')
  const node = String(nodeId || node_id || '').trim()
  if (!node) throw new Error('缺少节点')
  const names = listPortNames(ports)
  if (!names.length) throw new Error('请选择端口')
  return {
    node_id: node,
    ports: names,
    mode: resolvedMode,
    reason: reason == null || reason === '' ? null : String(reason).slice(0, 200),
    ticket_ref: ticketRef == null && ticket_ref == null
      ? null
      : String(ticketRef ?? ticket_ref).slice(0, 80),
    ttl: normalizeTtl(resolvedMode, ttl),
  }
}

function dropForbidden(value, depth = 0) {
  if (depth > 6 || value == null) return value
  if (Array.isArray(value)) return value.map((item) => dropForbidden(item, depth + 1))
  if (!isObject(value)) return value
  const out = {}
  for (const [key, item] of Object.entries(value)) {
    if (FORBIDDEN_KEY.test(key)) continue
    out[key] = dropForbidden(item, depth + 1)
  }
  return out
}

export function containsForbidden(value, depth = 0) {
  if (depth > 6 || value == null) return false
  if (typeof value === 'string') {
    return /(?:node_token|password|Bearer\s+\S+|COM\d+\s+raw)/i.test(value)
  }
  if (Array.isArray(value)) return value.some((item) => containsForbidden(item, depth + 1))
  if (!isObject(value)) return false
  return Object.entries(value).some(([key, item]) => FORBIDDEN_KEY.test(key) || containsForbidden(item, depth + 1))
}

function sanitizeTcp(value) {
  if (value == null || value === '') return null
  if (typeof value === 'boolean') return value
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string' && /^\d{1,5}$/.test(value)) return Number(value)
  if (isObject(value)) {
    const port = sanitizeTcp(value.port ?? value.tcp_port ?? value.listen)
    const listening = value.listening == null ? null : Boolean(value.listening)
    if (port == null && listening == null) return null
    return { port, listening }
  }
  return null
}

function sanitizeBinding(value) {
  if (value == null || value === '') return null
  if (typeof value === 'string' || typeof value === 'number') {
    return { device_id: String(value), state: null, wiring_generation: null, generation: null }
  }
  if (!isObject(value)) return null
  const clean = dropForbidden(value)
  const out = {
    device_id: missingValue(clean.device_id ?? clean.bound_device_id ?? null),
    state: missingValue(clean.state ?? clean.lease_state ?? null),
    wiring_generation: missingValue(clean.wiring_generation ?? clean.generation ?? null),
    generation: missingValue(clean.generation ?? clean.wiring_generation ?? null),
  }
  if (out.device_id == null && out.state == null && out.wiring_generation == null && out.generation == null) {
    return null
  }
  return out
}

export function sanitizeSnapshotPort(raw) {
  if (!isObject(raw) && typeof raw !== 'string') {
    return {
      com: null, selected: null, online: null, tcp: null,
      identity_state: null, skip_reason: null, binding: null,
    }
  }
  const src = typeof raw === 'string' ? { com: raw } : dropForbidden(raw)
  const identity = src.identity_state
  return {
    com: portCom(src),
    selected: src.selected == null && src.reg_enabled == null ? null : Boolean(src.selected ?? src.reg_enabled),
    online: src.online == null ? null : Boolean(src.online),
    tcp: sanitizeTcp(src.tcp ?? src.tcp_port ?? (src.tcp_endpoint ? true : null)),
    identity_state: identity === 'fresh' || identity === 'unknown' ? identity : null,
    skip_reason: missingValue(src.skip_reason ?? src.reason_code ?? null),
    binding: sanitizeBinding(src.binding ?? (src.bound_device_id || src.allocated
      ? { device_id: src.bound_device_id ?? src.device_id ?? null, state: src.allocated ? 'allocated' : (src.state ?? null) }
      : null)),
  }
}

export function sanitizeSnapshot(raw) {
  const src = isObject(raw) ? dropForbidden(raw) : {}
  const ports = Array.isArray(src.ports) ? src.ports : (Array.isArray(raw) ? raw : [])
  return {
    ports: ports.map(sanitizeSnapshotPort).filter((p) => p.com),
    collected_at: utcIso(src.collected_at ?? src.snapshot_at ?? src.ts_utc ?? null),
  }
}

export function sanitizeEvent(raw) {
  if (!isObject(raw)) return null
  const src = dropForbidden(raw)
  const seq = Number(src.seq)
  if (!Number.isInteger(seq) || seq < 1) return null
  return {
    session_id: missingValue(src.session_id ?? null),
    boot_id: missingValue(src.boot_id ?? null),
    seq,
    ts_utc: utcIso(src.ts_utc ?? src.ts ?? null),
    com: portCom(src),
    stage: missingValue(src.stage ?? null),
    result: missingValue(src.result ?? null),
    reason_code: missingValue(src.reason_code ?? null),
  }
}

export function sanitizeEventBatch(raw) {
  const src = isObject(raw) ? raw : { events: Array.isArray(raw) ? raw : [] }
  const events = (Array.isArray(src.events) ? src.events : [])
    .map(sanitizeEvent)
    .filter(Boolean)
    .sort((a, b) => a.seq - b.seq)
  const ack = Number(src.ack_seq)
  return {
    events,
    ack_seq: Number.isInteger(ack) && ack >= 0 ? ack : (events.length ? events[events.length - 1].seq : 0),
    gap: Boolean(src.gap),
  }
}

export function sanitizeSession(raw) {
  if (!isObject(raw)) {
    return {
      session_id: null, state: null, expires_at: null, node_id: null, ports: [],
      mode: null, collected_at: null, reject_reason: null, snapshot: { ports: [], collected_at: null },
      center: { ports: [], collected_at: null }, events: { events: [], ack_seq: 0, gap: false },
    }
  }
  const src = dropForbidden(raw)
  const state = SESSION_STATES.includes(src.state) ? src.state : (src.state == null ? null : null)
  const snapshotSrc = src.snapshot ?? src.result ?? src.endpoint_snapshot ?? src.endpoint ?? null
  const centerSrc = src.center ?? src.receipts ?? src.center_snapshot ?? src.center_ports ?? null
  const snapshot = snapshotSrc == null ? { ports: [], collected_at: utcIso(src.collected_at) } : sanitizeSnapshot(
    Array.isArray(snapshotSrc) ? { ports: snapshotSrc, collected_at: src.collected_at } : snapshotSrc,
  )
  const center = centerSrc == null ? { ports: [], collected_at: utcIso(src.center_collected_at) } : sanitizeSnapshot(
    Array.isArray(centerSrc) ? { ports: centerSrc, collected_at: src.center_collected_at } : centerSrc,
  )
  return {
    session_id: missingValue(src.session_id ?? src.id ?? null),
    state,
    expires_at: utcIso(src.expires_at),
    node_id: missingValue(src.node_id ?? null),
    ports: listPortNames(src.ports || []),
    mode: normalizeMode(src.mode),
    reason: missingValue(src.reason ?? null),
    ticket_ref: missingValue(src.ticket_ref ?? null),
    collected_at: utcIso(src.collected_at ?? snapshot.collected_at),
    center_collected_at: utcIso(src.center_collected_at ?? center.collected_at),
    reject_reason: missingValue(src.reject_reason ?? src.reason_code ?? null),
    site: missingValue(src.site ?? null),
    edition: missingValue(src.edition ?? src.distro ?? null),
    boot_id: missingValue(src.boot_id ?? null),
    operator: missingValue(src.operator ?? null),
    wiring_generation: missingValue(src.wiring_generation ?? null),
    snapshot,
    center,
    events: src.events ? sanitizeEventBatch(src.events) : { events: [], ack_seq: 0, gap: false },
  }
}

function comparableTcp(value) {
  if (value == null) return null
  if (typeof value === 'object') return value.port ?? (value.listening ? 'listening' : 'idle')
  return value
}

function comparableBinding(value) {
  if (value == null) return null
  if (typeof value !== 'object') return String(value)
  return [value.device_id, value.state, value.wiring_generation ?? value.generation]
    .map((v) => (v == null ? '' : String(v))).join('|')
}

export function compareReceipts(endpointPorts, centerPorts) {
  const endpoint = (endpointPorts || []).map(sanitizeSnapshotPort)
  const center = (centerPorts || []).map(sanitizeSnapshotPort)
  const names = []
  for (const row of [...endpoint, ...center]) {
    if (row.com && !names.includes(row.com)) names.push(row.com)
  }
  const fields = ['selected', 'online', 'tcp', 'identity_state', 'skip_reason', 'binding']
  return names.map((com) => {
    const left = endpoint.find((p) => p.com === com) || sanitizeSnapshotPort({ com })
    const right = center.find((p) => p.com === com) || sanitizeSnapshotPort({ com })
    const diffs = []
    for (const field of fields) {
      const a = field === 'tcp' ? comparableTcp(left[field]) : field === 'binding' ? comparableBinding(left[field]) : left[field]
      const b = field === 'tcp' ? comparableTcp(right[field]) : field === 'binding' ? comparableBinding(right[field]) : right[field]
      if (a !== b) diffs.push(field)
    }
    return { com, endpoint: left, center: right, diffs, match: diffs.length === 0 }
  })
}

export function filterEvents(events, query = {}) {
  const com = query.com ? normalizeCom(query.com) : null
  const stage = query.stage ? String(query.stage) : ''
  const result = query.result ? String(query.result) : ''
  const text = query.text ? String(query.text).trim().toLowerCase() : ''
  return (events || []).filter((ev) => {
    if (com && ev.com !== com) return false
    if (stage && ev.stage !== stage) return false
    if (result && ev.result !== result) return false
    if (!text) return true
    return EVENT_FIELDS.some((key) => String(ev[key] ?? '').toLowerCase().includes(text))
  })
}

export function remainingSeconds(expiresAt, nowMs = Date.now()) {
  const iso = utcIso(expiresAt)
  if (!iso) return null
  return Math.max(0, Math.ceil((Date.parse(iso) - nowMs) / 1000))
}

export function isExpired(session, nowMs = Date.now()) {
  if (!session) return false
  if (session.state === 'expired') return true
  const left = remainingSeconds(session.expires_at, nowMs)
  return left === 0
}

export function isTerminal(state) {
  return TERMINAL_STATES.includes(state)
}

export function parseHeartbeatHint(payload) {
  // 普通心跳只允许待取提示；忽略密钥、地址和命令字段。
  const pending = Boolean(payload && (payload.diag_pending === true || payload.diag_pending === 1))
  return { diag_pending: pending }
}

function encodeId(id) {
  return encodeURIComponent(String(id))
}

function jsonBody(data) {
  return { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }
}

export function createDiagClient({ request, now = () => Date.now(), openStream } = {}) {
  if (typeof request !== 'function') {
    throw new Error('诊断客户端需要注入 request')
  }

  async function startSession(input) {
    const payload = createSessionPayload(input)
    const raw = await request(DIAG_PREFIX + '/sessions', jsonBody(payload))
    const session = sanitizeSession(raw)
    if (!session.session_id) throw new Error('创建会话未返回 session_id')
    if (!session.state) session.state = 'queued'
    return session
  }

  async function getSession(sessionId) {
    const raw = await request(DIAG_PREFIX + '/sessions/' + encodeId(sessionId))
    const session = sanitizeSession(raw)
    if (isExpired(session, now()) && session.state && !isTerminal(session.state)) {
      session.state = 'expired'
    }
    return session
  }

  async function stopSession(sessionId) {
    const raw = await request(DIAG_PREFIX + '/sessions/' + encodeId(sessionId) + '/stop', jsonBody({}))
    return sanitizeSession(raw && isObject(raw) ? raw : { session_id: sessionId, state: 'revoked' })
  }

  async function getEvents(sessionId, after = 0) {
    const cursor = Number.isInteger(Number(after)) ? Number(after) : 0
    const raw = await request(DIAG_PREFIX + '/sessions/' + encodeId(sessionId) + '/events?after=' + cursor)
    return sanitizeEventBatch(raw)
  }

  function streamPath(sessionId) {
    return DIAG_PREFIX + '/sessions/' + encodeId(sessionId) + '/stream'
  }

  function subscribe(sessionId, handlers = {}) {
    if (typeof openStream !== 'function') return { close() {} }
    return openStream(streamPath(sessionId), {
      onMessage(msg) {
        const batch = sanitizeEventBatch(msg && msg.events ? msg : { events: [msg] })
        handlers.onBatch?.(batch)
      },
      onError: handlers.onError,
      onClose: handlers.onClose,
    }) || { close() {} }
  }

  return {
    startSession,
    getSession,
    stopSession,
    getEvents,
    streamPath,
    subscribe,
    now,
  }
}

export function resolveClient(input) {
  if (!input) return null
  if (typeof input.startSession === 'function') return input
  if (typeof input === 'function') return createDiagClient({ request: input })
  if (typeof input.request === 'function') return createDiagClient(input)
  return null
}

function fixturePort(com, fields) {
  return sanitizeSnapshotPort({ com, ...fields })
}

const COLLECTED_23 = '2026-12-24T09:40:00Z'
const COLLECTED_53 = '2026-12-24T09:41:00Z'
const CENTER_23 = '2026-12-24T09:39:30Z'
const CENTER_53 = '2026-12-24T09:40:50Z'

export const MOCK_FIXTURES = {
  'QUAMING-23': {
    nodeId: 'QUAMING-23',
    capabilities: { diag_v1: true, edition: 'main', boot_id: 'boot-23-aaa' },
    ports: ['COM4', 'COM5'],
    endpoint: {
      collected_at: COLLECTED_23,
      ports: [
        fixturePort('COM4', {
          selected: true, online: true, tcp: 9104, identity_state: 'unknown',
          skip_reason: 'weak_identity',
          binding: { device_id: null, state: 'provisional', wiring_generation: 3 },
        }),
        fixturePort('COM5', {
          selected: true, online: true, tcp: null, identity_state: null,
          skip_reason: 'missing_tcp', binding: null,
        }),
      ],
    },
    center: {
      collected_at: CENTER_23,
      ports: [
        fixturePort('COM4', {
          selected: true, online: true, tcp: 9104, identity_state: 'unknown',
          skip_reason: null,
          binding: { device_id: 'tmp-23-com4', state: 'provisional', wiring_generation: 3 },
        }),
        fixturePort('COM5', {
          selected: true, online: true, tcp: 9105, identity_state: 'fresh',
          skip_reason: null,
          binding: { device_id: 'dev-23-com5', state: 'bound', wiring_generation: 2 },
        }),
      ],
    },
    events: [
      { session_id: 'sess-23', boot_id: 'boot-23-aaa', seq: 1, ts_utc: '2026-12-24T09:40:01Z', com: 'COM4', stage: 'identity', result: 'partial', reason_code: 'sn_mac_missing' },
      { session_id: 'sess-23', boot_id: 'boot-23-aaa', seq: 2, ts_utc: '2026-12-24T09:40:02Z', com: 'COM5', stage: 'tcp', result: 'skip', reason_code: 'missing_tcp' },
      { session_id: 'sess-23', boot_id: 'boot-23-aaa', seq: 3, ts_utc: '2026-12-24T09:40:03Z', com: 'COM5', stage: 'register', result: 'blocked', reason_code: 'open_failed_or_busy' },
    ],
  },
  'QUAMING-53': {
    nodeId: 'QUAMING-53',
    capabilities: { diag_v1: true, edition: 'feat/RSB', boot_id: 'boot-53-bbb' },
    ports: ['COM5'],
    endpoint: {
      collected_at: COLLECTED_53,
      ports: [
        fixturePort('COM5', {
          selected: false, online: true, tcp: null, identity_state: null,
          skip_reason: 'lease_protected',
          binding: { device_id: 'dev-53-com5', state: 'granted', wiring_generation: 4 },
        }),
      ],
    },
    center: {
      collected_at: CENTER_53,
      ports: [
        fixturePort('COM5', {
          selected: false, online: true, tcp: null, identity_state: 'fresh',
          skip_reason: 'lease_protected',
          binding: { device_id: 'dev-53-com5', state: 'granted', wiring_generation: 4 },
        }),
      ],
    },
    events: [
      { session_id: 'sess-53', boot_id: 'boot-53-bbb', seq: 1, ts_utc: '2026-12-24T09:41:01Z', com: 'COM5', stage: 'share', result: 'blocked', reason_code: 'lease_protected' },
      { session_id: 'sess-53', boot_id: 'boot-53-bbb', seq: 2, ts_utc: '2026-12-24T09:41:02Z', com: 'COM5', stage: 'register', result: 'skip', reason_code: 'not_selected' },
    ],
  },
  legacy: {
    nodeId: 'QUAMING-23',
    capabilities: { diag_v1: false, client_version: '1.2.67' },
    ports: ['COM4', 'COM5'],
  },
}

export function mockSession(nodeId, mode = 'snapshot') {
  const fixture = MOCK_FIXTURES[nodeId]
  if (!fixture || !fixture.endpoint) return null
  const sessionId = nodeId === 'QUAMING-53' ? 'sess-53' : 'sess-23'
  return sanitizeSession({
    session_id: sessionId,
    state: 'completed',
    expires_at: mode === 'trace' ? '2026-12-24T09:50:00Z' : '2026-12-24T09:42:00Z',
    node_id: nodeId,
    ports: fixture.ports,
    mode,
    collected_at: fixture.endpoint.collected_at,
    center_collected_at: fixture.center.collected_at,
    site: 'lab',
    edition: fixture.capabilities.edition,
    boot_id: fixture.capabilities.boot_id,
    operator: 'ops@example.test',
    wiring_generation: nodeId === 'QUAMING-53' ? 4 : 3,
    snapshot: fixture.endpoint,
    center: fixture.center,
    events: { events: fixture.events, ack_seq: fixture.events.length, gap: false },
  })
}
