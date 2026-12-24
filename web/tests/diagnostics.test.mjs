/**
 * 远程诊断 v1 控制台模块
 * 运行：node --test tests/diagnostics.test.mjs（cwd=web）
 */
import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  DIAG_PREFIX, MISSING_TEXT, MOCK_FIXTURES, OLD_CLIENT_TEXT, QUEUE_TTL_SECONDS,
  TRACE_TTL_MAX_SECONDS, TRACE_TTL_SECONDS, canStartDiagnostics, capabilityStatus,
  compareReceipts, containsForbidden, createDiagClient, createSessionPayload,
  displayValue, filterEvents, hasDiagV1, isExpired, listPortNames, mockSession,
  normalizeTtl, parseHeartbeatHint, remainingSeconds, resolveClient, sanitizeEvent,
  sanitizeEventBatch, sanitizeSession, sanitizeSnapshot, sanitizeSnapshotPort,
} from '../src/diagClient.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const NOW = Date.parse('2026-12-24T09:40:00Z')

function recorder(handler) {
  const calls = []
  async function request(path, opts = {}) {
    const body = opts.body ? JSON.parse(opts.body) : null
    calls.push({ path, method: opts.method || 'GET', body })
    return handler(path, opts, body)
  }
  return { request, calls }
}

describe('capability and old client', () => {
  it('unknown authorization refuses start', () => {
    assert.equal(capabilityStatus(null), 'unknown')
    assert.equal(canStartDiagnostics(null), false)
    assert.equal(canStartDiagnostics(undefined), false)
  })
  it('legacy client without diag_v1 needs upgrade', () => {
    assert.equal(hasDiagV1(MOCK_FIXTURES.legacy.capabilities), false)
    assert.equal(capabilityStatus(MOCK_FIXTURES.legacy.capabilities), 'upgrade')
    assert.equal(OLD_CLIENT_TEXT, '需升级')
  })
  it('diag_v1 on object or list is accepted', () => {
    assert.equal(hasDiagV1({ diag_v1: true }), true)
    assert.equal(hasDiagV1(['diag_v1']), true)
    assert.equal(canStartDiagnostics(MOCK_FIXTURES['QUAMING-23'].capabilities), true)
  })
})

describe('session payload and ttl', () => {
  it('POST body only carries the whitelist start fields', () => {
    const payload = createSessionPayload({
      nodeId: 'QUAMING-23', ports: ['COM4', 'COM5'], mode: 'snapshot',
      reason: 'COM5 未上报', ticketRef: 'T-1859', ttl: 90,
    })
    assert.deepEqual(Object.keys(payload).sort(), ['mode', 'node_id', 'ports', 'reason', 'ticket_ref', 'ttl'])
    assert.deepEqual(payload.ports, ['COM4', 'COM5'])
    assert.equal(payload.ttl, 90)
    assert.equal(containsForbidden(payload), false)
  })
  it('defaults queue 120s, trace 600s and caps trace at 1800s', () => {
    assert.equal(normalizeTtl('snapshot'), QUEUE_TTL_SECONDS)
    assert.equal(normalizeTtl('snapshot', 999), QUEUE_TTL_SECONDS)
    assert.equal(normalizeTtl('trace'), TRACE_TTL_SECONDS)
    assert.equal(normalizeTtl('trace', 2400), TRACE_TTL_MAX_SECONDS)
  })
  it('rejects empty ports and invalid mode', () => {
    assert.throws(() => createSessionPayload({ nodeId: 'QUAMING-23', ports: [], mode: 'snapshot' }))
    assert.throws(() => createSessionPayload({ nodeId: 'QUAMING-23', ports: ['COM4'], mode: 'repair' }))
  })
})

describe('whitelist snapshot and events', () => {
  it('keeps snapshot port fields and drops serial, credentials, commands and files', () => {
    const clean = sanitizeSnapshot({
      collected_at: '2026-12-24T09:40:00Z',
      ports: [{
        com: 'COM4', selected: true, online: true, tcp: 9104, identity_state: 'unknown',
        skip_reason: 'weak_identity', binding: { device_id: 'tmp-23-com4', state: 'provisional' },
        serial_raw: 'U-Boot 2024', node_token: 'secret-token', command: 'reboot',
        file_path: 'C:\\\\logs\\\\elsb.log', password: 'x',
      }],
    })
    assert.deepEqual(Object.keys(clean.ports[0]).sort(), [
      'binding', 'com', 'identity_state', 'online', 'selected', 'skip_reason', 'tcp',
    ])
    assert.equal(clean.ports[0].tcp, 9104)
    assert.equal(JSON.stringify(clean).includes('secret-token'), false)
    assert.equal(JSON.stringify(clean).includes('U-Boot'), false)
    assert.equal(JSON.stringify(clean).includes('reboot'), false)
  })
  it('missing snapshot values stay null and display as 未采到', () => {
    const port = sanitizeSnapshotPort({ com: 'COM5' })
    assert.equal(port.selected, null)
    assert.equal(port.online, null)
    assert.equal(port.tcp, null)
    assert.equal(port.identity_state, null)
    assert.equal(port.skip_reason, null)
    assert.equal(port.binding, null)
    assert.equal(displayValue(port.tcp), MISSING_TEXT)
  })
  it('event envelope starts at seq 1 and drops extra fields', () => {
    assert.equal(sanitizeEvent({ seq: 0, com: 'COM4' }), null)
    const ev = sanitizeEvent({
      session_id: 'sess-23', boot_id: 'boot-23-aaa', seq: 1, ts_utc: '2026-12-24T09:40:01Z',
      com: 'com4', stage: 'identity', result: 'partial', reason_code: 'sn_mac_missing',
      serial_raw: 'login:', token: 'abc', command: 'cat /etc/passwd',
    })
    assert.equal(ev.seq, 1)
    assert.equal(ev.com, 'COM4')
    assert.deepEqual(Object.keys(ev).sort(), [
      'boot_id', 'com', 'reason_code', 'result', 'seq', 'session_id', 'stage', 'ts_utc',
    ])
    const batch = sanitizeEventBatch({
      events: [
        { seq: 2, com: 'COM5', stage: 'tcp', result: 'skip', reason_code: 'missing_tcp', ts_utc: '2026-12-24T09:40:02Z' },
        { seq: 1, com: 'COM4', stage: 'identity', result: 'partial', reason_code: 'sn_mac_missing', ts_utc: '2026-12-24T09:40:01Z' },
      ],
      ack_seq: 2, gap: true,
    })
    assert.deepEqual(batch.events.map((e) => e.seq), [1, 2])
    assert.equal(batch.ack_seq, 2)
    assert.equal(batch.gap, true)
  })
  it('ordinary heartbeat only exposes diag_pending', () => {
    const hint = parseHeartbeatHint({
      diag_pending: true, node_token: 'secret', url: 'https://evil.example/claim',
      command: 'reboot', address: '10.0.0.8',
    })
    assert.deepEqual(hint, { diag_pending: true })
    assert.deepEqual(parseHeartbeatHint({ ok: true }), { diag_pending: false })
  })
})

describe('receipt comparison with 23 COM4/5 and 53 COM5', () => {
  it('QUAMING-23 COM4 shows weak identity and COM5 missing TCP against center receipts', () => {
    const fx = MOCK_FIXTURES['QUAMING-23']
    const rows = compareReceipts(fx.endpoint.ports, fx.center.ports)
    assert.deepEqual(rows.map((r) => r.com), ['COM4', 'COM5'])
    const com4 = rows.find((r) => r.com === 'COM4')
    const com5 = rows.find((r) => r.com === 'COM5')
    assert.equal(com4.endpoint.identity_state, 'unknown')
    assert.equal(com4.endpoint.skip_reason, 'weak_identity')
    assert.ok(com4.diffs.includes('skip_reason') || com4.diffs.includes('binding'))
    assert.equal(com5.endpoint.tcp, null)
    assert.equal(com5.center.tcp, 9105)
    assert.ok(com5.diffs.includes('tcp'))
    assert.equal(displayValue(com5.endpoint.tcp), '未采到')
  })
  it('QUAMING-53 COM5 keeps lease protection and unselected share', () => {
    const fx = MOCK_FIXTURES['QUAMING-53']
    const rows = compareReceipts(fx.endpoint.ports, fx.center.ports)
    assert.equal(rows.length, 1)
    assert.equal(rows[0].com, 'COM5')
    assert.equal(rows[0].endpoint.selected, false)
    assert.equal(rows[0].endpoint.skip_reason, 'lease_protected')
    assert.equal(rows[0].endpoint.binding.state, 'granted')
    assert.ok(rows[0].diffs.includes('identity_state'))
  })
  it('parent ports may use com_name from node detail', () => {
    assert.deepEqual(listPortNames([{ com_name: 'COM4' }, { key: 'COM5' }]), ['COM4', 'COM5'])
  })
})

describe('event filter, expiry and stop helpers', () => {
  it('filters 23 events by port and stage', () => {
    const events = MOCK_FIXTURES['QUAMING-23'].events
    assert.deepEqual(filterEvents(events, { com: 'COM4' }).map((e) => e.reason_code), ['sn_mac_missing'])
    assert.equal(filterEvents(events, { stage: 'tcp' }).length, 1)
    assert.equal(filterEvents(events, { text: 'busy' })[0].com, 'COM5')
  })
  it('counts remaining seconds and marks expiry', () => {
    assert.equal(remainingSeconds('2026-12-24T09:42:00Z', NOW), 120)
    const session = mockSession('QUAMING-23')
    assert.equal(isExpired(session, NOW), false)
    assert.equal(isExpired(session, Date.parse('2026-12-24T09:42:00Z')), true)
    assert.equal(isExpired({ state: 'expired', expires_at: '2026-12-24T10:00:00Z' }, NOW), true)
  })
})

describe('injected request client', () => {
  it('creates a snapshot session on /api/diagnostics/sessions', async () => {
    const fake = recorder((path, opts, body) => {
      assert.equal(path, DIAG_PREFIX + '/sessions')
      assert.equal(opts.method, 'POST')
      assert.equal(body.node_id, 'QUAMING-23')
      assert.deepEqual(body.ports, ['COM4', 'COM5'])
      assert.equal(body.mode, 'snapshot')
      return {
        session_id: 'sess-23', state: 'queued', expires_at: '2026-12-24T09:42:00Z',
        node_token: 'must-not-leak',
      }
    })
    const client = createDiagClient({ request: fake.request, now: () => NOW })
    const session = await client.startSession({
      nodeId: 'QUAMING-23', ports: MOCK_FIXTURES['QUAMING-23'].ports,
      mode: 'snapshot', reason: '读取状态', ticketRef: 'T-23',
    })
    assert.equal(session.session_id, 'sess-23')
    assert.equal(session.state, 'queued')
    assert.equal(session.expires_at, '2026-12-24T09:42:00Z')
    assert.equal(JSON.stringify(session).includes('must-not-leak'), false)
  })

  it('loads 23 snapshot, compares receipts, then traces COM5', async () => {
    const fx = MOCK_FIXTURES['QUAMING-23']
    const fake = recorder((path) => {
      if (path === DIAG_PREFIX + '/sessions/sess-23') {
        return {
          ...mockSession('QUAMING-23'),
          snapshot: { ...fx.endpoint, ports: fx.endpoint.ports.map((p) => ({ ...p, serial_raw: 'xxxx' })) },
        }
      }
      if (path.startsWith(DIAG_PREFIX + '/sessions/sess-23/events')) {
        assert.match(path, /after=0$/)
        return { events: fx.events, ack_seq: 3, gap: false }
      }
      throw new Error('unexpected ' + path)
    })
    const client = createDiagClient({ request: fake.request, now: () => NOW })
    const session = await client.getSession('sess-23')
    const rows = compareReceipts(session.snapshot.ports, session.center.ports)
    assert.equal(rows.find((r) => r.com === 'COM5').endpoint.skip_reason, 'missing_tcp')
    const batch = await client.getEvents('sess-23', 0)
    assert.equal(filterEvents(batch.events, { com: 'COM5' }).length, 2)
    assert.equal(client.streamPath('sess-23'), DIAG_PREFIX + '/sessions/sess-23/stream')
  })

  it('covers 53 COM5 stop and revoked state', async () => {
    const fake = recorder((path, opts) => {
      if (path === DIAG_PREFIX + '/sessions' && opts.method === 'POST') {
        return { session_id: 'sess-53', state: 'queued', expires_at: '2026-12-24T09:50:00Z' }
      }
      if (path === DIAG_PREFIX + '/sessions/sess-53') return mockSession('QUAMING-53', 'trace')
      if (path === DIAG_PREFIX + '/sessions/sess-53/stop') {
        return { session_id: 'sess-53', state: 'revoked', expires_at: '2026-12-24T09:41:10Z' }
      }
      throw new Error('unexpected ' + path)
    })
    const client = resolveClient(fake.request)
    const started = await client.startSession({
      nodeId: 'QUAMING-53', ports: ['COM5'], mode: 'trace', reason: '在租保护', ttl: 600,
    })
    assert.equal(started.session_id, 'sess-53')
    const live = await client.getSession('sess-53')
    assert.equal(live.snapshot.ports[0].skip_reason, 'lease_protected')
    const stopped = await client.stopSession('sess-53')
    assert.equal(stopped.state, 'revoked')
  })

  it('marks collecting session expired from injected clock', async () => {
    const fake = recorder(() => ({
      session_id: 'sess-23', state: 'collecting', expires_at: '2026-12-24T09:39:00Z',
    }))
    const client = createDiagClient({ request: fake.request, now: () => NOW })
    const session = await client.getSession('sess-23')
    assert.equal(session.state, 'expired')
  })

  it('sanitizeSession drops reject payload secrets', () => {
    const session = sanitizeSession({
      session_id: 'sess-x', state: 'rejected', reject_reason: 'unauthorized',
      expires_at: '2026-12-24T09:42:00Z', cookie: 'sid=1', command: 'id',
    })
    assert.equal(session.state, 'rejected')
    assert.equal(session.reject_reason, 'unauthorized')
    assert.equal(JSON.stringify(session).includes('sid=1'), false)
  })
})

describe('NodeDiagnostics.vue contract', () => {
  const vue = readFileSync(join(here, '../src/NodeDiagnostics.vue'), 'utf8')
  it('is an independent component with injectable inputs mounted in CtrlRes', () => {
    assert.match(vue, /nodeId/)
    assert.match(vue, /ports/)
    assert.match(vue, /capabilities/)
    assert.match(vue, /diagClient\.mjs/)
    assert.match(vue, /读取状态/)
    assert.match(vue, /跟踪/)
    assert.match(vue, /需升级/)
    assert.doesNotMatch(vue, /from ['"]\.\/App\.vue['"]/)
    const app = readFileSync(join(here, '../src/App.vue'), 'utf8')
    assert.match(app, /<NodeDiagnostics v-if="diagNode\?\.diag_v1"/)
    assert.match(app, /:capabilities="diagNode" :request="api"/)
  })
})
