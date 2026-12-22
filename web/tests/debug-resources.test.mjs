import test from 'node:test'
import assert from 'node:assert/strict'
import { creationPayload, nodeOptions, sections } from '../src/debug-resources.mjs'

const rows = ['n1', 'n2', 'n3'].flatMap(node_id => [
  { node_id, node_name: 'desk', kind: 'tcp-com', key: 'COM3', resource_id: node_id + 's' },
  { node_id, node_name: 'desk', kind: 'powercom', key: 'relay:CH1', power_dev: 'relay', resource_id: node_id + 'p' },
])

test('node first, same port names do not merge across nodes', () => {
  assert.equal(nodeOptions(rows).length, 3)
  assert.deepEqual(sections(rows, [], ''), [])
  assert.equal(sections(rows, ['n1','n2'], '').length, 4)
  assert.deepEqual(sections(rows, ['n2'], 'com3')[0].rows, [rows[2]])
})
test('creation needs no text and does not send notes from unselected rows', () => {
  assert.deepEqual(creationPayload(rows.slice(0,2), { n3s: 'ignored' }, {}, 'create-1'), {
    resource_ids: ['n1s','n1p'], labels: {}, roles: {}, request_id: 'create-1', minutes: 30,
  })
  const data = creationPayload(rows, { n1p: ' debug ' }, { n1p: true, n1s: true }, 'create-2')
  assert.deepEqual(data.labels, { n1p: 'debug' })
  assert.deepEqual(data.roles, { n1p: 'board_id' })
})
