import test from 'node:test'
import assert from 'node:assert/strict'
import { aggregateDevices, virtualPowerTargets } from '../src/powerresDevices.js'

test('bull1 includes virtual CH1/2 and physical CH3/4 exactly once, respecting masked names', () => {
  const rows = [1, 2, 3, 4].map(channel => ({
    node_id: 'DT28', power_dev: 'bull1', channel, bound: channel > 2,
  }))
  const target = virtualPowerTargets([
    { ...rows[0], kind: 'powercom', name: 'COM3', device_id: 'DBG-1' },
    { ...rows[1], kind: 'powercom' },
    { ...rows[2], kind: 'powercom', state: 'CONFLICT' },
  ])
  assert.equal(target(rows[0]), '虚拟设备 · COM3 · DBG-1')
  assert.equal(target(rows[1]), '虚拟设备')
  assert.equal(target({ ...rows[0], node_id: 'DT29' }), undefined)
  assert.equal(target({ ...rows[0], power_dev: 'bull2' }), undefined)
  assert.equal(aggregateDevices(rows, target)[0].bound_channels, 4)
  assert.equal(aggregateDevices(rows)[0].bound_channels, 2)
})
