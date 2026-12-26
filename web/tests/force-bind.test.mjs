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

import { replacementState } from '../src/wirelogAssociation.js'

test('full device offers two idle replacements and submits the selected revision', () => {
  const owned = [1, 2, 3].map(slot => ({node_id:'old', slot, revision:'r'+slot,
    bound_device_id:'dev', can_force_rebind:slot !== 1}))
  const source = {...row, replace_required:true}
  const state = replacementState([source, ...owned], 'dev')
  assert.equal(state.required, true)
  assert.deepEqual(state.options, owned.slice(1))
  assert.deepEqual(forceBindBody(source, 'dev', 'checked', state.options[1]).replace,
    {node_id:'old',slot:3,expected_revision:'r3'})
  assert.equal(replacementState(owned, 'dev').required, true)
})

test('full device with no eligible replacement explains the block', () => {
  const source = {...row, replace_required:true}
  assert.deepEqual(replacementState([source], 'dev'), {required:true, options:[]})
  assert.equal(forceBindBody(source, 'dev', 'checked'), null)
  const src = readFileSync(new URL('../src/App.vue', import.meta.url),'utf8')
  assert.match(src, /replacement.required && !replacementOptions.length[^]*当前无可替换端口/)
  assert.match(src, /el-select v-else-if="replacement.required"/)
})
