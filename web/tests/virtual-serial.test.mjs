import test from 'node:test'
import assert from 'node:assert/strict'
import { virtualSerialTargets, serialPoolCounts } from '../src/virtualSerial.mjs'

const row = { node_id: 'DT28', com: 'COM21', slot: 1 }
const other = { ...row, node_id: 'DT29' }
const binding = { kind: 'tcp-com', node_id: 'DT28', key: 'com21', device_id: 'DBG-1', name: 'kit' }

test('resource pool, node detail and serial picker match node and COM, never slot alone', () => {
  const target = virtualSerialTargets([binding])
  assert.equal(target(row), '虚拟设备 · kit · DBG-1')
  assert.equal(target({ com_name: ' COM21 ' }, 'DT28'), target(row))
  assert.equal(target({ node_id: 'DT28', com_name: 'COM21' }), target(row))
  assert.equal(target(other), undefined)
  assert.equal(target({ ...row, com: 'COM22' }), undefined)
  assert.equal(virtualSerialTargets([{ ...binding, kind: 'powercom' }])(row), undefined)
})

test('masked serial bindings stay anonymous and only pool entries change counts', () => {
  const target = virtualSerialTargets([{ kind: 'tcp-com', node_id: 'DT28', key: 'COM21' }])
  assert.equal(target(row), '虚拟设备')
  assert.deepEqual(serialPoolCounts([{}], [row, other], target), { bound: 2, pool: 1 })
  assert.deepEqual(serialPoolCounts([row], [other], target), { bound: 1, pool: 1 })
  assert.deepEqual(serialPoolCounts([], [row], virtualSerialTargets([])), { bound: 0, pool: 1 })
})
