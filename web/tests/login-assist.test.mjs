import test from 'node:test'
import assert from 'node:assert/strict'
import { loginDigits, phoneBrowser, scanLink, scanValue } from '../src/loginAssist.js'

test('Windows stays desktop regardless of screen width or touch support', () => {
  for (const ua of ['Windows NT 10.0; Win64; x64', 'Windows Phone 10.0 Android Mobile', 'Macintosh', 'Linux']) {
    assert.equal(phoneBrowser(ua), false)
  }
})
test('mobile browsers use phone authorization UI', () => {
  assert.ok(phoneBrowser('Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) Mobile/15'))
  assert.ok(phoneBrowser('Mozilla/5.0 (Linux; Android 14) Chrome Mobile Safari'))
})

test('WeChat on Android without Mobile can authorize, Windows WeChat cannot', () => {
  assert.equal(phoneBrowser('Android 14; MicroMessenger/8.0'), true)
  assert.equal(phoneBrowser('Windows NT 10.0 MicroMessenger/3.9'), false)
})

test('QR opens the same TRES base without copying the current route or query', () => {
  const scan = 'A_b-' + '5'.repeat(39)
  for (const [page, base] of [
    ['https://host/tres201?other=value#/device/3', 'https://host/tres201/'],
    ['http://host:9100/index.html#previous', 'http://host:9100/'],
  ]) {
    const link = scanLink(scan, page)
    assert.equal(link, base + '?assist=1#scan=' + scan)
    assert.equal(scanValue(link), scan)
    assert.equal(scanValue(link.replace('assist=1', 'assist=1&from=wechat')), scan)
  }
  assert.equal(scanValue('TRES-LOGIN:' + scan), scan)
  for (const bad of ['not a QR', 'TRES-LOGIN:123456', 'https://host/#scan=' + scan,
    'https://host/?assist=1#scan=123456', 'javascript:x?assist=1#scan=' + scan]) {
    assert.equal(scanValue(bad), null)
  }
})

test('phone login preserves zeros and accepts full-width digits and pasted groups', () => {
  assert.equal(loginDigits('０01 ２３４'), '001234')
  assert.equal(loginDigits('012-345'), '012345')
  assert.equal(loginDigits('1234567'), '1234567')
  assert.equal(loginDigits('123a456'), '123a456')
})
