import test from 'node:test'
import assert from 'node:assert/strict'
import { phoneBrowser } from '../src/loginAssist.js'

test('Windows stays desktop regardless of screen width or touch support', () => {
  for (const ua of ['Windows NT 10.0; Win64; x64', 'Windows Phone 10.0 Android Mobile', 'Macintosh', 'Linux']) {
    assert.equal(phoneBrowser(ua), false)
  }
})
test('mobile browsers use phone authorization UI', () => {
  assert.ok(phoneBrowser('Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) Mobile/15'))
  assert.ok(phoneBrowser('Mozilla/5.0 (Linux; Android 14) Chrome Mobile Safari'))
})
