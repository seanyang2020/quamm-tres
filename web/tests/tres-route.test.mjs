/**
 * TRES hash 路由解析 / 构建 / 旧链接兼容 / 重复路由不写历史
 * 运行：node --test tests/tres-route.test.mjs（cwd=web）
 */
import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  parseTresRoute,
  buildTresHash,
  hashesEquivalent,
  planHistoryWrite,
  routeFromPageKey,
} from '../src/tresRoute.mjs'

describe('build / parse top pages', () => {
  it('covers canonical top-level hashes', () => {
    const cases = [
      ['#/devices', { page: 'devices', deviceType: null }],
      ['#/scheduling', { page: 'scheduling', schedulingTab: 'leases' }],
      ['#/onboarding', { page: 'onboarding' }],
      ['#/credentials', { page: 'credentials' }],
      ['#/ctrlres', { page: 'ctrlres', ctrlresCard: 'comres' }],
      ['#/settings', { page: 'settings' }],
    ]
    for (const [hash, want] of cases) {
      const got = parseTresRoute(hash)
      assert.equal(got.matched, true, hash)
      assert.equal(got.page, want.page, hash)
      if (want.deviceType !== undefined) assert.equal(got.deviceType, want.deviceType)
      if (want.schedulingTab) assert.equal(got.schedulingTab, want.schedulingTab)
      if (want.ctrlresCard) assert.equal(got.ctrlresCard, want.ctrlresCard)
      assert.equal(buildTresHash(got), hash)
      assert.equal(got.replace, false)
    }
  })

  it('round-trips device detail with encoding', () => {
    const id = '相 册/#dev'
    const hash = buildTresHash({ page: 'device', deviceId: id })
    assert.equal(hash, '#/device/' + encodeURIComponent(id))
    const got = parseTresRoute(hash)
    assert.equal(got.page, 'device')
    assert.equal(got.deviceId, id)
    assert.equal(buildTresHash(got), hash)
  })
})

describe('device center type / status deep links', () => {
  it('parses type and optional status', () => {
    const typed = parseTresRoute('#/devices/type/QM102V')
    assert.equal(typed.page, 'devices')
    assert.equal(typed.deviceType, 'QM102V')
    assert.equal(typed.status, 'all')
    assert.equal(buildTresHash(typed), '#/devices/type/QM102V')

    const encoded = parseTresRoute('#/devices/type/' + encodeURIComponent('机型 A'))
    assert.equal(encoded.deviceType, '机型 A')

    const st = parseTresRoute('#/devices/type/__all__?status=offline')
    assert.equal(st.deviceType, '__all__')
    assert.equal(st.status, 'offline')
    assert.equal(buildTresHash(st), '#/devices/type/__all__?status=offline')

    const online = parseTresRoute('#/devices/type/__all__?status=online')
    assert.equal(online.status, 'online')
  })

  it('drops unknown status back to all', () => {
    const got = parseTresRoute('#/devices/type/QM102V?status=nope')
    assert.equal(got.status, 'all')
    assert.equal(buildTresHash(got), '#/devices/type/QM102V')
    assert.equal(got.replace, true)
  })
})

describe('ctrlres card links and extras', () => {
  it('parses card query and keeps node_id/com', () => {
    const power = parseTresRoute('#/ctrlres?card=powerres')
    assert.equal(power.page, 'ctrlres')
    assert.equal(power.ctrlresCard, 'powerres')
    assert.equal(buildTresHash(power), '#/ctrlres?card=powerres')

    const settings = parseTresRoute('#/ctrlres?card=settings')
    assert.equal(settings.ctrlresCard, 'settings')

    const extra = parseTresRoute('#/ctrlres?node_id=n1&com=COM3')
    assert.equal(extra.ctrlresCard, 'comres')
    assert.equal(extra.extraQuery.node_id, 'n1')
    assert.equal(extra.extraQuery.com, 'COM3')
    assert.equal(buildTresHash(extra), '#/ctrlres?node_id=n1&com=COM3')
  })
})

describe('legacy compatibility', () => {
  it('maps old hashes onto current pages and asks replace', () => {
    const wirelog = parseTresRoute('#/wirelog')
    assert.equal(wirelog.page, 'ctrlres')
    assert.equal(wirelog.ctrlresCard, 'comres')
    assert.equal(wirelog.canonical, '#/ctrlres')
    assert.equal(wirelog.replace, true)

    const power = parseTresRoute('#/powerres')
    assert.equal(power.ctrlresCard, 'powerres')
    assert.equal(power.canonical, '#/ctrlres?card=powerres')
    assert.equal(power.replace, true)

    const dash = parseTresRoute('#/dashboard')
    assert.equal(dash.page, 'devices')
    assert.equal(dash.canonical, '#/devices')
    assert.equal(dash.replace, true)

    const board = parseTresRoute('#/board')
    assert.equal(board.page, 'devices')
    assert.equal(board.replace, true)

    const root = parseTresRoute('#/')
    assert.equal(root.page, 'devices')
    assert.equal(root.canonical, '#/devices')
    assert.equal(root.replace, true)

    const empty = parseTresRoute('')
    assert.equal(empty.page, 'devices')
    assert.equal(empty.canonical, '#/devices')
    assert.equal(empty.replace, true)

    const tabSettings = parseTresRoute('#/ctrlres?card=comres&tab=settings')
    assert.equal(tabSettings.ctrlresCard, 'settings')
    assert.equal(tabSettings.canonical, '#/ctrlres?card=settings')
    assert.equal(tabSettings.replace, true)

    const tabOnly = parseTresRoute('#/ctrlres?tab=settings')
    assert.equal(tabOnly.ctrlresCard, 'settings')
    assert.equal(tabOnly.canonical, '#/ctrlres?card=settings')
  })

  it('keeps existing #/device/{id} links', () => {
    const got = parseTresRoute('#/device/dev_27d2173a89')
    assert.equal(got.page, 'device')
    assert.equal(got.deviceId, 'dev_27d2173a89')
    assert.equal(got.replace, false)
  })
})

describe('unknown hash fallback', () => {
  it('falls back to devices overview with replace', () => {
    const got = parseTresRoute('#/not-a-page')
    assert.equal(got.matched, false)
    assert.equal(got.unknown, true)
    assert.equal(got.page, 'devices')
    assert.equal(got.canonical, '#/devices')
    assert.equal(got.replace, true)
  })
})

describe('history write plan', () => {
  it('does not push when the canonical route is unchanged', () => {
    const next = parseTresRoute('#/devices')
    assert.deepEqual(planHistoryWrite('#/devices', next), { mode: 'none', hash: '#/devices' })
    assert.deepEqual(
      planHistoryWrite('#/ctrlres?card=powerres', parseTresRoute('#/ctrlres?card=powerres')),
      { mode: 'none', hash: '#/ctrlres?card=powerres' },
    )
  })

  it('replaces aliases instead of pushing a duplicate page', () => {
    const next = parseTresRoute('#/wirelog')
    assert.deepEqual(planHistoryWrite('#/wirelog', next), { mode: 'replace', hash: '#/ctrlres' })
    assert.deepEqual(planHistoryWrite('', parseTresRoute('')), { mode: 'replace', hash: '#/devices' })
  })

  it('pushes when navigating to a different internal route', () => {
    const next = { page: 'devices', deviceType: 'QM102V', status: 'all' }
    assert.deepEqual(planHistoryWrite('#/devices', next), {
      mode: 'push',
      hash: '#/devices/type/QM102V',
    })
    assert.deepEqual(
      planHistoryWrite('#/ctrlres', { page: 'ctrlres', ctrlresCard: 'powerres' }),
      { mode: 'push', hash: '#/ctrlres?card=powerres' },
    )
  })

  it('treats equivalent hashes as the same route', () => {
    assert.equal(hashesEquivalent('#/wirelog', '#/ctrlres'), true)
    assert.equal(hashesEquivalent('#/dashboard', '#/devices'), true)
    assert.equal(hashesEquivalent('#/devices', '#/scheduling'), false)
  })
})

describe('scan hash passthrough', () => {
  it('does not rewrite login QR hashes', () => {
    const hash = '#scan=' + 'a'.repeat(43)
    const got = parseTresRoute(hash)
    assert.equal(got.passthrough, true)
    assert.equal(got.replace, false)
    assert.equal(got.canonical, hash)
  })
})

describe('routeFromPageKey', () => {
  it('maps sidebar and legacy keys', () => {
    assert.equal(buildTresHash(routeFromPageKey('devices')), '#/devices')
    assert.equal(buildTresHash(routeFromPageKey('wirelog')), '#/ctrlres')
    assert.equal(buildTresHash(routeFromPageKey('powerres')), '#/ctrlres?card=powerres')
    assert.equal(buildTresHash(routeFromPageKey('dashboard')), '#/devices')
    assert.equal(
      buildTresHash(routeFromPageKey('ctrlres', { ctrlresCard: 'settings' })),
      '#/ctrlres?card=settings',
    )
  })
})

describe('scheduling tab query', () => {
  it('round-trips non-default tabs', () => {
    const q = parseTresRoute('#/scheduling?tab=queue')
    assert.equal(q.page, 'scheduling')
    assert.equal(q.schedulingTab, 'queue')
    assert.equal(buildTresHash(q), '#/scheduling?tab=queue')
    const bad = parseTresRoute('#/scheduling?tab=nope')
    assert.equal(bad.schedulingTab, 'leases')
    assert.equal(bad.canonical, '#/scheduling')
  })
})
