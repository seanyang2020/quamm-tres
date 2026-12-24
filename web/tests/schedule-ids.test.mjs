import { test } from 'node:test'
import assert from 'node:assert/strict'
import { scheduleId } from '../src/scheduleIds.js'

test('虚拟编号与普通编号等长，保留类型与尾号', () => {
  const lease = scheduleId('DL-112233445566e2161fde')
  const device = scheduleId('DBG-f1dfeab8aedfd08bbad2')
  assert.equal(lease, 'DL-…e2161fde')
  assert.equal(device, 'DBG-…fd08bbad2')
  assert.equal(lease.length, 'L-9890fc0d56'.length)
  assert.equal(device.length, 'dev_edf0d720eb'.length)
})

test('普通编号和短编号原样显示，空值显示占位符', () => {
  for (const id of ['L-9890fc0d56', 'dev_edf0d720eb', 'DBG-short', 'DL-123']) {
    assert.equal(scheduleId(id), id)
  }
  assert.equal(scheduleId(null), '-')
})
