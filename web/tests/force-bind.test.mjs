import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { associationOwnerText, forceBindBody } from '../src/wirelogAssociation.js'
import { isBindableDeviceListed, MAX_POWER_CHANNELS } from '../src/powerresBindTargets.js'

const row = {can_force_rebind:true, slot:7, revision:'v1', owner_type:'virtual', owner_device_id:'DBG-A'}
test('only confirmed idle virtual migration with a reviewed replacement', () => {
  const full = {...row, replace_required:true}
  const other = {node_id:'old', slot:11, revision:'v2', bound_device_id:'dev', can_force_rebind:true}
  assert.equal(forceBindBody(full, 'dev', 'test'), null)
  assert.equal(forceBindBody(row, 'dev', '  '), null)
  assert.equal(forceBindBody({...row, runtime_busy:true}, 'dev', 'test'), null)
  assert.deepEqual(forceBindBody(full, 'dev', ' checked ', other), {
    slot:7, device_id:'dev', force:true, confirm:true, reason:'checked', expected_revision:'v1',
    expected_owner_type:'virtual', expected_owner_device_id:'DBG-A',
    replace:{node_id:'old',slot:11,expected_revision:'v2'},
  })
})
test('ownership labels, admin actions and refresh', () => {
  assert.match(associationOwnerText(row), /虚拟设备.*DBG-A/)
  assert.match(associationOwnerText({...row,owner_type:'physical',owner_device_id:'a'}), /实体设备.*a/)
  assert.match(associationOwnerText({owner_type:'conflict',owner_conflicts:['a','b']}), /冲突.*a.*b/)
  assert.equal(associationOwnerText({owner_type:'none'}), '未绑定')
  const src = readFileSync(new URL('../src/App.vue',import.meta.url),'utf8')
  assert.match(src,/v-if="canManageWirelogAssociation\(\)"[^>]*selectPortTarget\(row\)/)
  const flow = src.slice(src.indexOf('async function forceAssociation'),src.indexOf('async function loadWirelogAssociation'))
  assert.match(flow,/!canManageWirelogAssociation[\s\S]*prompt\([\s\S]*confirm\([\s\S]*catch \{ return \}[\s\S]*force-bind/)
  assert.match(flow,/loadWirelogAssociation\(\).*loadDevices\(\).*refreshVirtualBindings/)
  assert.doesNotMatch(flow,/location.reload/)
})
test('offline PowerCom target remains selectable', () => {
  for (const status of ['offline','ignored','pending_removal','retired']) {
    assert.equal(isBindableDeviceListed({device_id:'a',status}),status==='offline')
  }
  assert.equal(MAX_POWER_CHANNELS,3)
})
