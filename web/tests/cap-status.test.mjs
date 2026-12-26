import test from 'node:test'
import assert from 'node:assert/strict'
import { capStatusTagType, capStatusLabel } from '../src/capStatus.js'

test('PowerCom card uses channel status even with an offline device hint', () => {
  for (const [status, tag] of [['available', 'success'], ['degraded', 'warning'], ['unavailable', 'info']]) {
    const item = { kind: 'power', status, status_reasons: ['DEVICE_OFFLINE'] }
    assert.equal(capStatusLabel(item), status)
    assert.equal(capStatusTagType(item), tag)
  }
})
