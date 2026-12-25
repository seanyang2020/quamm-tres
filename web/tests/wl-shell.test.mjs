/**
 * TRES 串口 Shell URL：根路径 / 子路径、虚拟设备字段映射、不再走 console-url。
 * 运行：node --test tests/wl-shell.test.mjs（cwd=web）
 */
import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  buildWlShellUrl,
  debugSerialOpenError,
  debugSerialToWlRow,
  hubShellFallbackUrl,
  openDebugSerialShell,
  openWlShellPage,
} from '../src/wlShell.mjs'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const readSrc = (name) => readFileSync(join(root, 'src', name), 'utf8')

const serial = {
  kind: 'tcp-com',
  node_id: 'n-dt28',
  node_ip: '172.16.10.144',
  key: 'COM19',
  com: 'COM19',
  slot: 3,
  baud: 115200,
  endpoint: 'tcp://172.16.10.144:9273',
  source: { node_id: 'n-dt28', node_ip: '172.16.10.144', slot: 3 },
}

function parseShell(url) {
  const u = new URL(url)
  return { pathname: u.pathname, params: u.searchParams }
}

describe('buildWlShellUrl', () => {
  it('builds TRES shell.html with node_id/slot and related params at site root', () => {
    const { url, rel } = buildWlShellUrl({
      nodeId: 'n-dt28', slot: '3', name: 'COM19', tty: 'COM19', baud: '115200',
      pathname: '/', origin: 'http://tres.test',
    })
    assert.equal(rel.startsWith('/shell.html?'), true)
    const { pathname, params } = parseShell(url)
    assert.equal(pathname, '/shell.html')
    assert.equal(params.get('node_id'), 'n-dt28')
    assert.equal(params.get('slot'), '3')
    assert.equal(params.get('name'), 'COM19')
    assert.equal(params.get('tty'), 'COM19')
    assert.equal(params.get('baud'), '115200')
    assert.equal(params.get('nl_api'), 'api/wirelog/nodes/n-dt28/ports/3/shell-newline')
    assert.equal(url.includes('/shell#'), false)
    assert.equal(url.includes('console-url'), false)
  })

  it('keeps reverse-proxy subpath for /tres201 and /tres201/', () => {
    for (const pathname of ['/tres201', '/tres201/', '/tres201/index.html']) {
      const { url } = buildWlShellUrl({
        nodeId: 'n1', slot: '1', name: 'COM12', tty: 'COM12', baud: '115200',
        pathname, origin: 'http://tres.test',
      })
      const { pathname: path, params } = parseShell(url)
      assert.equal(path, '/tres201/shell.html', pathname)
      assert.equal(params.get('node_id'), 'n1')
      assert.equal(params.get('slot'), '1')
    }
  })
})

describe('debug serial mapping', () => {
  it('maps virtual device serial fields onto the COMRes shell row', () => {
    const row = debugSerialToWlRow({
      kind: 'tcp-com', key: 'COM19', baud: 115200, endpoint: serial.endpoint,
      source: serial.source,
    })
    assert.equal(row.node_id, 'n-dt28')
    assert.equal(row.slot, 3)
    assert.equal(row.com, 'COM19')
    assert.equal(row.tty, 'COM19')
    assert.equal(row.baud, 115200)
    assert.equal(row.endpoint, serial.endpoint)
    assert.equal(row.node_ip, '172.16.10.144')
    assert.equal(debugSerialOpenError(serial), '')
  })

  it('refuses missing node_id or slot instead of opening a guessed URL', () => {
    assert.equal(debugSerialOpenError({ kind: 'tcp-com', slot: 1, endpoint: serial.endpoint }), '该串口缺少节点信息')
    assert.equal(debugSerialOpenError({ kind: 'tcp-com', node_id: 'n1', endpoint: serial.endpoint }), '该串口缺少槽位信息')
    assert.equal(debugSerialOpenError({ kind: 'powercom', node_id: 'n1', slot: 1 }), '该串口缺少节点信息')
  })

  it('builds hub fallback from node_ip and reported COM/baud/endpoint', () => {
    const row = debugSerialToWlRow(serial)
    assert.equal(
      hubShellFallbackUrl(row, { ip: row.node_ip }),
      'http://172.16.10.144:8787/shell?com=COM19&endpoint=tcp%3A%2F%2F172.16.10.144%3A9273&baud=115200',
    )
  })
})

describe('openDebugSerialShell', () => {
  it('opens shell.html under the current subpath and does not call console-url', async () => {
    const fetches = []
    const opened = []
    const result = await openDebugSerialShell(serial, {
      pathname: '/tres201/',
      origin: 'http://tres.test',
      fetchImpl: async (url, init) => {
        fetches.push({ url, method: init && init.method })
        return { ok: true }
      },
      openImpl: (href, target) => { opened.push({ href, target }) },
    })
    assert.equal(result.opened, true)
    assert.equal(opened.length, 1)
    assert.equal(opened[0].target, '_blank')
    const { pathname, params } = parseShell(opened[0].href)
    assert.equal(pathname, '/tres201/shell.html')
    assert.equal(params.get('node_id'), 'n-dt28')
    assert.equal(params.get('slot'), '3')
    assert.equal(params.get('name'), 'COM19')
    assert.equal(params.get('tty'), 'COM19')
    assert.equal(params.get('baud'), '115200')
    assert.equal(fetches.length, 1)
    assert.equal(fetches[0].method, 'HEAD')
    assert.ok(fetches.every((f) => !String(f.url).includes('/api/comres/console-url')))
  })

  it('warns and skips open when slot is missing', async () => {
    const warnings = []
    const opened = []
    const result = await openDebugSerialShell(
      { kind: 'tcp-com', node_id: 'n1', com: 'COM19', endpoint: serial.endpoint },
      {
        pathname: '/',
        origin: 'http://tres.test',
        warn: (msg) => warnings.push(msg),
        fetchImpl: async () => { throw new Error('should not probe') },
        openImpl: (href) => { opened.push(href) },
      },
    )
    assert.equal(result.opened, false)
    assert.deepEqual(warnings, ['该串口缺少槽位信息'])
    assert.deepEqual(opened, [])
  })
})

describe('openWlShellPage probe fallback', () => {
  it('asks before opening when HEAD is not ok', async () => {
    const opened = []
    let asked = ''
    const result = await openWlShellPage({
      url: 'http://tres.test/tres201/shell.html?node_id=n1&slot=1',
      pathname: '/tres201/',
      hubUrl: 'http://172.16.10.144:8787/shell?com=COM19',
      fetchImpl: async () => ({ ok: false, status: 404 }),
      openImpl: (href) => { opened.push(href) },
      confirmUnreachable: async ({ message, base, hub }) => {
        asked = message
        assert.equal(base, '/tres201/')
        assert.equal(hub, 'http://172.16.10.144:8787/shell?com=COM19')
        return false
      },
    })
    assert.equal(result.opened, false)
    assert.deepEqual(opened, [])
    assert.match(asked, /Shell 页探活失败/)
    assert.match(asked, /\/tres201\/shell\.html/)
  })
})

describe('source wiring', () => {
  it('virtual device detail no longer requests /api/comres/console-url', () => {
    const debug = readSrc('DebugResources.vue')
    const cap = readSrc('DebugCapability.vue')
    assert.match(debug, /openDebugSerialShell/)
    assert.doesNotMatch(debug, /\/api\/comres\/console-url/)
    assert.match(cap, /slot != null/)
  })

  it('App.vue COMRes openWlShell uses the shared shell.html builder', () => {
    const app = readSrc('App.vue')
    assert.match(app, /from '\.\/wlShell\.mjs'/)
    assert.match(app, /buildWlShellUrl/)
    assert.match(app, /openWlShellPage/)
    assert.match(app, /String\(Number\(\(row && row\.slot\) \|\| 1\)\)/)
  })
})
