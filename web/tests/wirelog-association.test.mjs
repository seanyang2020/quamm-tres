import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  associationAction, associationActionLabel, associationBindBody,
  associationBlockedReason, associationConfirmText, associationMatchText,
  associationOwnerText, canAssociatePort, filterAssociationOptions,
  associationFilters, updateAssociationFilters, associationNodes, isDeviceLeased, sortAssociationOptions,
} from '../src/wirelogAssociation.js'

const idle = { device_id: 'dev-a', display_name: '板A', status: 'available' }
const leased = { device_id: 'dev-a', display_name: '板A', status: 'occupied', holder_email: 'u@x', lease_id: 'L1' }

const unbound = {
  node_id: 'n1', node_name: 'desk', slot: 1, com_name: 'COM3', endpoint: 'tcp://h:1',
  bound_device_id: null, bound_name: null, mac: 'aa:bb', sn: 'SN1',
  reason: '未匹配，请核实接线', busy: false, usb: 'USB123',
}
const mine = {
  ...unbound, slot: 2, com_name: 'COM4', bound_device_id: 'dev-a', bound_name: '板A',
  reason: '匹配 dev-a',
}
const other = {
  ...unbound, slot: 3, com_name: 'COM5', bound_device_id: 'dev-b', bound_name: '板B',
  reason: '匹配 dev-b，实测身份与目标不一致', usb: null,
}
const busy = { ...unbound, slot: 4, busy: true }

test('lease and busy block bind/rebind/unbind', () => {
  assert.equal(isDeviceLeased(idle), false)
  assert.equal(isDeviceLeased(leased), true)
  assert.equal(canAssociatePort(unbound, idle), true)
  assert.equal(canAssociatePort(busy, idle), false)
  assert.equal(canAssociatePort(unbound, leased), false)
  assert.equal(associationBlockedReason(busy, idle), '串口占用中，不能改绑')
  assert.equal(associationBlockedReason(unbound, leased), '设备在租，不能改绑')
})

test('owner and match basis stay visible', () => {
  assert.equal(associationOwnerText(unbound), '未绑定')
  assert.equal(associationOwnerText(other), '板B · dev-b')
  assert.match(associationMatchText(unbound), /未匹配/)
  assert.match(associationMatchText(unbound), /MAC aa:bb/)
  assert.match(associationMatchText(unbound), /SN SN1/)
  assert.match(associationMatchText(unbound), /USB USB123/)
})

test('action kind follows current binding', () => {
  assert.equal(associationAction(unbound, 'dev-a'), 'bind')
  assert.equal(associationAction(mine, 'dev-a'), 'unbind')
  assert.equal(associationAction(other, 'dev-a'), 'rebind')
  assert.equal(associationActionLabel('rebind'), '改绑')
})

test('confirm text requires risk review and POST body uses expected_* + confirm', () => {
  const text = associationConfirmText('rebind', other, idle)
  assert.match(text, /当前归属：板B · dev-b/)
  assert.match(text, /匹配依据：/)
  assert.match(text, /实测身份与目标不一致/)
  assert.match(text, /请先核实接线/)
  assert.deepEqual(associationBindBody(unbound, 'dev-a', false), {
    slot: 1, expected_com: 'COM3', device_id: 'dev-a', expected_device_id: null,
    expected_usb: 'USB123', confirm: true, unbind: false,
  })
  assert.deepEqual(associationBindBody(mine, 'dev-a', true), {
    slot: 2, expected_com: 'COM4', device_id: 'dev-a', expected_device_id: 'dev-a',
    expected_usb: 'USB123', confirm: true, unbind: true,
  })
  assert.equal(associationBindBody(other, 'dev-a', false).expected_usb, null)
})

test('options sort current device first and filter by COM/owner', () => {
  const sorted = sortAssociationOptions([other, unbound, mine], 'dev-a')
  assert.deepEqual(sorted.map((r) => r.slot), [2, 1, 3])
  assert.equal(filterAssociationOptions([unbound, mine, other], 'com5').length, 1)
  assert.equal(filterAssociationOptions([unbound, mine, other], '板B')[0].slot, 3)
})

test('App.vue exposes admin association entry and explicit confirm POST', () => {
  const src = readFileSync(new URL('../src/App.vue', import.meta.url), 'utf8')
  const helper = readFileSync(new URL('../src/wirelogAssociation.js', import.meta.url), 'utf8')
  assert.match(src, /\/api\/wirelog\/association-options\?device_id=/)
  assert.match(src, /\/api\/wirelog\/nodes\/' \+ row\.node_id \+ '\/bind/)
  assert.match(src, /openWirelogAssociation/)
  assert.match(src, /canManageWirelogAssociation/)
  assert.match(src, /associationBindBody/)
  assert.match(src, /设备在租，不能改绑/)
  assert.match(helper, /confirm: true/)
  assert.match(helper, /expected_usb/)
  assert.match(helper, /expected_device_id/)
})

test('rank and search multi-interface evidence, echo the reviewed revision', () => {
  const candidate = {...unbound, match_level:'candidate', ips:['172.16.60.208'], revision:'rev1'}
  const conflict = {...mine, bound_device_id:null, match_level:'conflict'}
  const verified = {...other, match_level:'verified', interfaces:[{iface:'eth0',mac:'00:0e:c6:7b:24:ba'}]}
  const sorted = sortAssociationOptions([candidate, conflict, verified, mine], 'dev-a')
  assert.deepEqual(sorted, [mine, verified, candidate, conflict])
  assert.equal(filterAssociationOptions(sorted, '60.208')[0], candidate)
  assert.equal(filterAssociationOptions(sorted, 'eth0')[0], verified)
  assert.equal(associationBindBody(candidate, 'dev-a', false).expected_revision, 'rev1')
})

test('offline nodes remain selectable and runtime occupancy is excluded from available counts', () => {
  const offline = { ...unbound, node_status: 'offline', node_ip: '192.0.2.1', can_force_rebind: true }
  const busy = { ...offline, slot: 7, runtime_busy: true, busy: true }
  const rows = [offline, busy, { ...mine, node_id: 'n10' }]
  const node = associationNodes(rows).find(n => n.id === 'n1')
  assert.match(node.label, /desk.*192\.0\.2\.1.*offline/)
  assert.deepEqual([node.available, node.total], [1, 2])
  assert.deepEqual(filterAssociationOptions(rows, '', 'n1'), [offline, busy])
  assert.equal(canAssociatePort(busy, idle), false)
})

test('node and keyword intersect for COM, slot, owner and bound device', () => {
  const virtual = { ...unbound, slot: 47, owner_type: 'virtual', owner_device_id: 'Virtual-ABC' }
  const rows = [virtual, mine, { ...virtual, node_id: 'n2' }]
  for (const q of [' com3 ', '47', 'virtual-abc', '虚拟设备']) {
    assert.deepEqual(filterAssociationOptions(rows, q, 'n1'), [virtual])
  }
  assert.deepEqual(filterAssociationOptions(rows, 'DEV-A', 'n1'), [mine])
})

test('CtrlRes source slot clears on filter changes and reset restores all rows from empty state', () => {
  const rows = [unbound, mine, { ...mine, node_id: 'n2' }]
  const visible = f => filterAssociationOptions(rows, f.keyword, f.nodeId, f.slot)
  const initial = associationFilters(unbound)
  assert.deepEqual(visible(initial), [unbound])
  assert.deepEqual(visible(updateAssociationFilters(initial, { nodeId: 'n2' })), [rows[2]])
  assert.deepEqual(visible(updateAssociationFilters(initial, { keyword: 'COM4' })), [mine])
  assert.deepEqual(visible(updateAssociationFilters(initial, { keyword: 'COM99' })), [])
  assert.deepEqual(visible(associationFilters()), rows)
})
