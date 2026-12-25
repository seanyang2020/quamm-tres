import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  MAX_POWER_CHANNELS,
  countEnabledPowerBindings,
  powerChannelBindBlocked,
  powerChannelBindBlockReason,
} from '../src/powerresBindTargets.js'

function enabled(n) {
  return Array.from({ length: n }, (_, i) => ({ channel: i + 1, enabled: true }))
}

test('电源通道上限常量为 3，与后端 MAX_POWER_CHANNELS 对齐', () => {
  assert.equal(MAX_POWER_CHANNELS, 3)
})

test('0/1/2 条 enabled 绑定可继续新增', () => {
  for (const n of [0, 1, 2]) {
    const rows = enabled(n)
    assert.equal(countEnabledPowerBindings(rows), n)
    assert.equal(powerChannelBindBlocked(rows), false)
    assert.equal(powerChannelBindBlockReason(rows), '')
  }
})

test('第 3 条 enabled 绑定后阻止新增', () => {
  const rows = enabled(3)
  assert.equal(countEnabledPowerBindings(rows), 3)
  assert.equal(powerChannelBindBlocked(rows), true)
  assert.equal(powerChannelBindBlockReason(rows), '已绑定 3 路电源，需先解绑后再绑定')
})

test('enabled=false 的停用绑定不计入上限', () => {
  const rows = [
    { channel: 1, enabled: true },
    { channel: 2, enabled: false },
    { channel: 3, enabled: false },
  ]
  assert.equal(countEnabledPowerBindings(rows), 1)
  assert.equal(powerChannelBindBlocked(rows), false)
  assert.equal(powerChannelBindBlockReason(rows), '')

  const twoEnabledOneDisabled = [
    { channel: 1, enabled: true },
    { channel: 2, enabled: true },
    { channel: 3, enabled: false },
  ]
  assert.equal(countEnabledPowerBindings(twoEnabledOneDisabled), 2)
  assert.equal(powerChannelBindBlocked(twoEnabledOneDisabled), false)
})

test('空列表与缺省 enabled 字段按可绑定处理', () => {
  assert.equal(countEnabledPowerBindings([]), 0)
  assert.equal(countEnabledPowerBindings(null), 0)
  assert.equal(powerChannelBindBlocked([{ channel: 1 }, { channel: 2 }]), false)
  assert.equal(powerChannelBindBlocked([{ channel: 1 }, { channel: 2 }, { channel: 3 }]), true)
})
