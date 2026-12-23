import test from 'node:test'
import assert from 'node:assert/strict'
import { claimInstruction, creationPayload, idleTcpTarget, nodeOptions, sections } from '../src/debug-resources.mjs'

const rows = ['n1', 'n2', 'n3'].flatMap(node_id => [
  { node_id, node_name: 'desk', kind: 'tcp-com', key: 'COM3', resource_id: node_id + 's' },
  { node_id, node_name: 'desk', kind: 'powercom', key: 'relay:CH1', power_dev: 'relay', resource_id: node_id + 'p' },
])

test('node first, same port names do not merge across nodes', () => {
  assert.equal(nodeOptions(rows).length, 3)
  assert.deepEqual(sections(rows, [], ''), [])
  assert.equal(sections(rows, ['n1','n2'], '').length, 4)
  assert.deepEqual(sections(rows, ['n2'], 'com3')[0].rows, [rows[2]])
})
test('creation needs no text and does not send notes from unselected rows', () => {
  assert.deepEqual(creationPayload(rows.slice(0,2), { n3s: 'ignored' }, {}, 'create-1'), {
    resource_ids: ['n1s','n1p'], labels: {}, roles: {}, request_id: 'create-1', minutes: 30,
  })
  const data = creationPayload(rows, { n1p: ' debug ' }, { n1p: true, n1s: true }, 'create-2')
  assert.deepEqual(data.labels, { n1p: 'debug' })
  assert.deepEqual(data.roles, { n1p: 'board_id' })
})

test('node invitation uses claim and excludes device notes', () => {
  const data = { device_id: 'D1', claim_code: 'secret', expires_at: '2030-01-01T12:00:00Z', name: 'untrusted' }
  const text = claimInstruction(data)
  assert.ok(text.includes('res_debug_claim(device_id="D1", claim_code="secret", agent_info='))
  assert.ok(text.includes(data.expires_at))
  assert.ok(text.includes('res_debug_device_renew(device_id="D1", extra_minutes=4320)'))
  assert.doesNotMatch(text, /指定账号|untrusted|res_debug_accept/)
  assert.match(claimInstruction({ ...data, targeted: true }), /指定账号/)
})

test('idle TCP confirmation is limited to the selected resource on the same node', () => {
  const conflict = { ...rows[0], force_allowed: true, busy_reason: 'tcp_idle' }
  assert.equal(idleTcpTarget(rows, conflict), rows[0])
  assert.equal(idleTcpTarget(rows.slice(1), conflict), undefined)
  for (const change of [{ resource_id: 'other' }, { node_id: 'n2' }, { key: 'COM7' },
    { force_allowed: false }, { busy_reason: 'tcp_active' }, rows[1]]) {
    assert.equal(idleTcpTarget(rows, { ...conflict, ...change }), undefined)
  }
})

test('shared invitation uses the recipient account without transferring device ownership', () => {
  const text = claimInstruction({ device_id: 'DBG-123', claim_code: 'one-time', shared: true,
    expires_at: '2030-01-01T12:00:00Z' })
  assert.match(text, /res_debug_claim.*DBG-123.*one-time/)
  assert.match(text, /自己的 TRES 凭据/)
  assert.doesNotMatch(text, /res_debug_device_renew|res_debug_accept/)
})
