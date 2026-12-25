import test from 'node:test'
import assert from 'node:assert/strict'
import {
  bindingHint, canEditBinding, canReuseCard, claimInstruction, conflictBindingHint,
  creationPayload, debugLeaseActionLabel, debugLeaseConfirmText, deviceEditPayload, editPool, filterEditPool, idsChanged, idleTcpTarget, labelsFor,
  locateBoundCard, lookupPool, nodeOptions, otherBoundPower, parseCatalog, powerCount, resourceLabel, resourceLocked,
  rolesFor, sections, shareFields, shareScopeText,
} from '../src/debug-resources.mjs'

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

test('creation and edit payloads carry share settings and clear lists unless restricted', () => {
  const created = creationPayload(rows.slice(0, 1), {}, {}, 'create-3', {
    share_scope: 'restricted', allowed_emails: ['a@lab.test'], allowed_agent_labels: ['LabAgent'],
  })
  assert.equal(created.share_scope, 'restricted')
  assert.deepEqual(created.allowed_emails, ['a@lab.test'])
  assert.deepEqual(created.allowed_agent_labels, ['LabAgent'])
  assert.deepEqual(shareFields({ share_scope: 'private', allowed_emails: ['a@lab.test'] }), {
    share_scope: 'private', allowed_emails: [], allowed_agent_labels: [],
  })
  assert.equal(shareScopeText('private'), '个人独享')
  const payload = deviceEditPayload('DBG-1', {
    name: 'kit', purpose: 'debug', product: '', instructions: '', labels: {},
    share_scope: 'shared', allowed_emails: ['keep@lab.test'], allowed_agent_labels: ['x'],
  })
  assert.equal(payload.changes.share_scope, 'shared')
  assert.deepEqual(payload.changes.allowed_emails, [])
  assert.deepEqual(payload.changes.allowed_agent_labels, [])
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

const boundRow = {
  ...rows[0], device_id: 'DBG-1', name: 'kit', can_apply: true, state: 'IDLE',
}

test('create catalog prefers available_resources and falls back to resources', () => {
  const unique = parseCatalog({
    resources: rows, available_resources: [rows[1]], bound_resources: [boundRow], cards: [],
  })
  assert.equal(unique.unique, true)
  assert.deepEqual(unique.available, [rows[1]])
  assert.equal(unique.bound[0].device_id, 'DBG-1')
  const legacy = parseCatalog({ resources: rows })
  assert.equal(legacy.unique, false)
  assert.deepEqual(legacy.available, rows)
  assert.deepEqual(legacy.bound, [])
  assert.deepEqual(parseCatalog({ available_resources: [] }).available, [])
})

test('bound resources locate a visible card and hide occupancy without permission', () => {
  const cards = [{ device_id: 'DBG-1', name: 'kit', masked: false, state: 'IDLE' }]
  assert.equal(locateBoundCard(cards, boundRow).device_id, 'DBG-1')
  assert.equal(bindingHint(boundRow, cards), '已绑定到 kit')
  assert.equal(locateBoundCard(cards, { ...boundRow, device_id: null, name: null }), null)
  assert.match(bindingHint({ ...boundRow, device_id: null, name: null, state: 'GRANTED' }, cards), /无权查看/)
  assert.equal(locateBoundCard([{ device_id: 'DBG-1', masked: true }], boundRow), null)
})

test('idle reuse uses bound membership for the same device', () => {
  const card = { device_id: 'DBG-1', serial_channels: [rows[0]], power_channels: [] }
  assert.equal(canReuseCard(card, [rows[1]], [boundRow]), true)
  assert.equal(canReuseCard(card, [rows[1]], [{ ...boundRow, device_id: 'DBG-9' }]), false)
  assert.equal(canReuseCard(card, rows, []), true)
  assert.equal(canReuseCard(card, [rows[1]], []), false)
  assert.equal(canReuseCard(card, [rows[1]], [boundRow], true), true)
  assert.equal(lookupPool([rows[1]], [boundRow]).length, 2)
})

test('idle owner or admin may edit bindings from current plus unbound resources', () => {
  assert.equal(canEditBinding({ state: 'IDLE', owns_device: true, device_expires_at: 'x' }, false), true)
  assert.equal(canEditBinding({ state: 'IDLE', owns_device: false, device_expires_at: 'x' }, true), true)
  assert.equal(canEditBinding({ state: 'GRANTED', owns_device: true, device_expires_at: 'x' }, true), false)
  assert.equal(canEditBinding({ state: 'IDLE', owns_device: false, device_expires_at: 'x' }, false), false)
  const pool = editPool([rows[0]], [rows[1], rows[2]])
  assert.deepEqual(pool.map(r => r.resource_id), ['n1s', 'n1p', 'n2s'])
})

test('resource edits keep notes and submit full ids, roles, labels and confirm', () => {
  const selected = [rows[0], rows[1]]
  const payload = deviceEditPayload('DBG-1', {
    name: 'kit', purpose: 'debug', product: '', instructions: 'keep',
    labels: labelsFor(['n1s', 'n1p'], { n1s: ' console ', n1p: 'board' }),
  }, {
    resource_ids: selected.map(r => r.resource_id),
    roles: rolesFor(selected, { n1p: true }),
  })
  assert.deepEqual(payload.changes.resource_ids, ['n1s', 'n1p'])
  assert.deepEqual(payload.resource_ids, ['n1s', 'n1p'])
  assert.equal(payload.confirm, true)
  assert.deepEqual(payload.changes.roles, { n1p: 'board_id' })
  assert.deepEqual(payload.roles, { n1p: 'board_id' })
  assert.deepEqual(payload.changes.labels, { n1s: 'console', n1p: 'board' })
  assert.equal(payload.changes.name, 'kit')
  assert.equal(payload.changes.purpose, 'debug')
  assert.equal(idsChanged(['n1s'], ['n1s']), false)
  assert.equal(idsChanged(['n1s'], ['n1s', 'n1p']), true)
})

test('edit locks extra power after three channels and conflict names the bound device', () => {
  const powers = ['a', 'b', 'c'].map(id => ({ resource_id: id, kind: 'powercom' }))
  assert.equal(powerCount(powers), 3)
  assert.equal(resourceLocked({ resource_id: 'd', kind: 'powercom' }, powers, ['a', 'b', 'c']), true)
  assert.equal(resourceLocked({ resource_id: 's', kind: 'tcp-com' }, powers, ['a', 'b', 'c']), false)
  assert.equal(
    conflictBindingHint({ resource_id: 'n1s' }, [boundRow], [{ device_id: 'DBG-1', name: 'kit' }]),
    '已绑定到 kit',
  )
  const meta = deviceEditPayload('DBG-1', {
    name: 'kit', purpose: 'debug', product: 'p', instructions: '', labels: { n1s: '' },
  })
  assert.equal(meta.confirm, undefined)
  assert.equal(meta.changes.resource_ids, undefined)
})

test('PowerCom channels identify the controller even on the same node and channel', () => {
  const base = { node_name: 'QUAMING-54', kind: 'powercom', channel: 2 }
  const a = { ...base, com: 'COM17', key: 'quam54-cmd-com17:CH2', power_dev: 'quam54-cmd-com17' }
  const b = { ...base, com: 'COM18', key: 'power_com18:CH2', power_dev: 'power_com18' }
  assert.equal(resourceLabel(a), 'QUAMING-54 · COM17 · quam54-cmd-com17:CH2')
  assert.equal(resourceLabel(b), 'QUAMING-54 · COM18 · power_com18:CH2')
  assert.equal(resourceLabel({ ...b, key: undefined }), resourceLabel(b))
  assert.equal(resourceLabel({ ...base, key: a.key }), 'QUAMING-54 · quam54-cmd-com17:CH2')
  assert.equal(resourceLabel(rows[0]), 'desk · COM3')
})

test('editing CH2 surfaces CH1 on the same strip before unrelated ports and preserves hidden selections', () => {
  const ch1 = { ...rows[1], com: 'COM34' }
  const ch2 = { ...ch1, resource_id: 'ch2', key: 'relay:CH2' }
  const pool = editPool([rows[0], ch2], [rows[2], rows[3], ch1, ch2])
  assert.deepEqual(pool, [rows[0], ch2, ch1, rows[2], rows[3]])
  assert.deepEqual(filterEditPool(pool, 'powercom', ' com34 '), [ch2, ch1])
  assert.deepEqual(filterEditPool(pool, '', 'relay:ch1'), [ch1, rows[3]])
  assert.deepEqual(filterEditPool(pool, 'tcp-com', 'CH1'), [])
  assert.deepEqual(filterEditPool(pool, '', ''), [rows[0], ch2, ch1, rows[2], rows[3]])
})

test('editor explains other bindings on this strip without offering them for selection', () => {
  const current = { ...rows[1], device_id: 'me' }
  const other = { ...current, key: 'relay:CH2', resource_id: 'ch2', device_id: 'other', name: 'COM3' }
  const bound = [current, other, rows[3], { ...other, power_dev: 'another' }]
  assert.deepEqual(otherBoundPower([current], bound, 'me'), [other])
  assert.equal(bindingHint(other, []), '已绑定到 COM3')
  assert.deepEqual(otherBoundPower([rows[0]], bound, 'me'), [])
  assert.deepEqual(editPool([current], []), [current])
})

test('force-release confirmation names the exact reserved lease and resources', () => {
  const row = {
    display_name: 'QUAMING-DT28 · COM20', device_id: 'DBG-433e7f6fa7', lease_id: 'DL-72def5d33',
    state: 'RESERVED', origin: 'node',
    coms: [{ node_name: 'QUAMING-DT28', node_ip: '172.16.10.28', com: 'COM20' }],
    powercom: [{ node_name: 'QUAMING-DT28', node_ip: '172.16.10.28', power_dev: 'bull1', channel: 2 }],
  }
  assert.equal(debugLeaseActionLabel(row), '释放预留')
  const text = debugLeaseConfirmText(row)
  for (const part of ['QUAMING-DT28 · COM20', 'DBG-433e7f6fa7', '172.16.10.28', 'COM20', 'bull1 CH2',
    'DL-72def5d33', 'RESERVED', 'node', '取消该预留']) {
    assert.match(text, new RegExp(part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))
  }
  assert.equal(debugLeaseActionLabel({ state: 'GRANTED' }), '强制回收')
  assert.equal(debugLeaseActionLabel({ state: 'RELEASING' }, true), '重试释放')
})
