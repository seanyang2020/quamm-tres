import { test } from 'node:test'
import assert from 'node:assert/strict'
import { DEVICE_ID_WIDTH, LEASE_ID_WIDTH, displayDeviceName, scheduleId, shortId } from '../src/scheduleIds.js'

test('虚拟编号与普通编号等长，保留类型与尾号', () => {
  const lease = scheduleId('DL-112233445566e2161fde')
  const device = scheduleId('DBG-f1dfeab8aedfd08bbad2')
  assert.equal(lease, 'DL-…e2161fde')
  assert.equal(device, 'DBG-…fd08bbad2')
  assert.equal(lease.length, 'L-9890fc0d56'.length)
  assert.equal(device.length, 'dev_edf0d720eb'.length)
  assert.equal(LEASE_ID_WIDTH, 12)
  assert.equal(DEVICE_ID_WIDTH, 14)
})

test('普通编号和短编号原样显示，空值显示占位符', () => {
  for (const id of ['L-9890fc0d56', 'dev_edf0d720eb', 'DBG-short', 'DL-123']) {
    assert.equal(scheduleId(id), id)
  }
  assert.equal(scheduleId(null), '-')
})

test('shortId 按显式类型固定字符宽度', () => {
  assert.equal(shortId('DL-0123456789abcdef0123', 'lease').length, 12)
  assert.equal(shortId('DBG-0123456789abcdef0123', 'device').length, 14)
  assert.equal(shortId('', 'device'), '')
  assert.equal(shortId('dev_1234567890', 'device'), 'dev_1234567890')
})

test('新虚拟编号直接与普通设备/租约等长并原样显示，可直接用于申请', () => {
  const lease = 'DL-8898a07e0'
  const device = 'DBG-8898a07e09'
  assert.equal(LEASE_ID_WIDTH, 12)
  assert.equal(DEVICE_ID_WIDTH, 14)
  assert.equal(lease.length, 12)
  assert.equal(device.length, 14)
  assert.equal(shortId(lease, 'lease'), lease)
  assert.equal(shortId(device, 'device'), device)
  assert.equal(scheduleId(lease), lease)
  assert.equal(scheduleId(device), device)
})

test('未命名设备回退文案不暴露完整编号', () => {
  assert.equal(displayDeviceName('', 'DBG-0123456789abcdef0123', true), '未命名虚拟设备')
  assert.equal(displayDeviceName('DBG-0123456789abcdef0123', 'DBG-0123456789abcdef0123', true), '未命名虚拟设备')
  assert.equal(displayDeviceName('', 'dev_1234567890'), '未命名设备')
  assert.equal(displayDeviceName('正常名称', 'dev_1234567890'), '正常名称')
})