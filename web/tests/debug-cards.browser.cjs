const { chromium } = require('playwright-core')
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')

// 浏览器布局回归：虚拟设备卡片等高对齐、编号/名称统一宽度、详情卡片可达。
// 运行：NODE_PATH=<含 playwright-core 的 node_modules> CHROME=/bin/google-chrome node web/tests/debug-cards.browser.cjs
const dist = path.resolve(__dirname, '../dist')
const FULL_DEVICE = 'DBG-0123456789abcdef0123'
const FULL_LEASE = 'DL-abcdef0123456789abcd'
const cards = [
  {
    device_id: FULL_DEVICE, lease_id: FULL_LEASE,
    name: 'QUAMING-53 · COM12 · 1 路电源 · 55d10 很长的虚拟设备名称用于验证截断',
    owned: true, owns_device: true, state: 'IDLE', source: 'tres', product: 'QM102V',
    purpose: '很长的用途说明用于验证单行截断与悬浮提示', device_expires_at: '2027-01-01T00:00:00Z',
    remaining_seconds: 1800,
    serial_channels: [{ resource_id: 'r1', kind: 'tcp-com', node_id: 'n1', node_name: 'QUAMING-53', key: 'COM12', baud: 115200, role: 'main', access: 'control' }],
    power_channels: [{ resource_id: 'r2', kind: 'powercom', node_id: 'n1', node_name: 'QUAMING-53', key: 'relay:CH1', power_dev: 'relay', channel: 1 }],
  },
  {
    device_id: 'DBG-aaaaaaaaaaaaaaaaaaaa', lease_id: 'DL-bbbbbbbbbbbbbbbbbbbb',
    name: '', owned: true, owns_device: true, state: 'IDLE', source: 'tres', product: '', purpose: '',
    device_expires_at: '2027-01-01T00:00:00Z', remaining_seconds: 1800, serial_channels: [], power_channels: [],
  },
  {
    device_id: 'DBG-cccccccccccccccccccc', lease_id: 'DL-dddddddddddddddddddd',
    name: '占用中的虚拟设备', owned: true, owns_device: true, state: 'GRANTED', origin: 'web', source: 'tres',
    product: 'XOS', purpose: '占用态卡片会多出到期时间和交接按钮', device_expires_at: '2027-01-01T00:00:00Z',
    remaining_seconds: 1200, serial_channels: [], power_channels: [],
  },
  {
    device_id: 'masked123456', name: '本机创建的虚拟设备', masked: true, state: 'RESERVED', source: 'node',
    remaining_seconds: 600, serial_channels: [], power_channels: [],
  },
]

const api = (pathname) => {
  if (pathname === '/api/auth/setup-status') return { needs_setup: false }
  if (pathname === '/api/auth/me') return { email: 'admin@example.com', role: 'admin', name: 'Admin' }
  if (pathname === '/api/version') return { version: 'test', name: 'Quamm TRES', stage: 'stable' }
  if (pathname === '/api/health') return { status: 'ok' }
  if (pathname === '/api/product-types') return []
  if (pathname === '/api/build-servers') return []
  if (pathname === '/api/dashboard') return {}
  if (pathname === '/api/devices') return []
  if (pathname === '/api/comres/resources') return { allocated: [], bound: [], pool: [], inactive: [], reach_summary: { total: 0, ok: 0, fail: 0 } }
  if (pathname === '/api/debug/resources') return { available_resources: [], bound_resources: [], cards, heartbeat_seconds: 0 }
  if (pathname === '/api/debug/releasing') return []
  if (pathname === '/api/leases') return [{ lease_id: FULL_LEASE, device_id: FULL_DEVICE, display_name: cards[0].name, virtual: true, state: 'GRANTED', origin: 'web', email: 'admin@example.com', name: 'Admin', expires_at: '2099-01-01T00:00:00Z' }]
  if (pathname === '/api/queue') return { items: [], current: null, counts: {} }
  if (pathname === '/api/anomalies') return { offline: [], suspect: [], cleanup: [] }
  if (pathname === '/api/notices') return []
  if (pathname === '/api/patrol/runs') return []
  return []
}

;(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME })
  try {
    const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } })
    const errors = []
    page.on('pageerror', (e) => errors.push(e.message))
    const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.woff2': 'font/woff2' }
    await page.route('**/*', async (route) => {
      const url = new URL(route.request().url())
      if (url.pathname.startsWith('/api/')) {
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify(api(url.pathname)) })
      }
      let rel = url.pathname === '/' ? 'index.html' : url.pathname.slice(1)
      const file = path.join(dist, rel)
      if (fs.existsSync(file) && fs.statSync(file).isFile()) {
        return route.fulfill({ contentType: mime[path.extname(file)] || 'application/octet-stream', body: fs.readFileSync(file) })
      }
      return route.fulfill({ status: 404, body: '' })
    })

    await page.goto('http://tres.test/')
    await page.waitForSelector('.cat-card')
    await page.locator('.cat-card', { hasText: '虚拟设备' }).click()
    await page.waitForSelector('.devices article')

    // 1) 卡片大小对齐：同屏所有卡片等宽等高
    const boxes = await page.locator('.devices article').evaluateAll((els) => els.map((el) => {
      const r = el.getBoundingClientRect()
      return { w: r.width, h: r.height }
    }))
    assert.equal(boxes.length, cards.length)
    for (const b of boxes) {
      assert.ok(Math.abs(b.w - boxes[0].w) <= 1, '卡片宽度应一致: ' + JSON.stringify(boxes))
      assert.ok(Math.abs(b.h - boxes[0].h) <= 1, '卡片高度应一致: ' + JSON.stringify(boxes))
    }

    // 2) 编号统一宽度：设备编号 14 字符、租约编号 12 字符；未命名回退不显示完整 DBG
    const compact = await page.locator('.devices article').evaluateAll((els) => els.map((el) => ({
      text: el.innerText,
      id: el.querySelector('.card-id-row .entity-id')?.textContent.trim() || '',
      idWidth: el.querySelector('.card-id-row .entity-id')?.style.width || '',
      lease: el.querySelector('.card-lease-row .entity-id')?.textContent.trim() || '',
      leaseWidth: el.querySelector('.card-lease-row .entity-id')?.style.width || '',
    })))
    assert.equal(compact[0].id.length, 14)
    assert.equal(compact[0].idWidth, '14ch')
    assert.equal(compact[0].lease.length, 12)
    assert.equal(compact[0].leaseWidth, '12ch')
    assert.ok(compact[0].text.includes('未命名') === false)
    assert.ok(compact[1].text.includes('未命名虚拟设备'), '未命名虚拟设备应回退为统一文案')
    assert.ok(!compact[1].text.includes('DBG-aaaaaaaaaaaaaaaaaaaa'), '未命名卡片不应回退显示完整 DBG 编号')

    // 2b) 卡片直接展示已申请的串口 / 电源能力卡片
    const caps = await page.locator('.devices article').first().locator('.card-cap').allInnerTexts()
    assert.equal(caps.length, 2, '卡片应展示 2 项能力: ' + JSON.stringify(caps))
    assert.ok(caps.some((t) => t.includes('串口') && t.includes('COM12') && t.includes('115200')), '串口能力卡: ' + JSON.stringify(caps))
    assert.ok(caps.some((t) => t.includes('电源') && t.includes('CH1')), '电源能力卡: ' + JSON.stringify(caps))
    assert.ok(compact[1].text.includes('未绑定串口 / 电源资源'), '无资源卡片应展示占位文案')

    // 3) 悬浮显示完整编号 + 复制入口
    await page.locator('.devices article .card-id-row .entity-id').first().hover()
    await page.waitForTimeout(300)
    const tipText = (await page.locator('.el-popper:visible').allTextContents()).join(' ')
    assert.ok(tipText.includes(FULL_DEVICE), '悬浮应显示完整设备编号')
    assert.ok(tipText.includes('复制'), '悬浮应保留复制入口')

    // 4) 点击设备 ID 打开设备卡片（详情）并对齐正常设备关键区块
    await page.locator('.devices article .card-id-row .entity-id').first().click()
    await page.waitForSelector('.vdev-detail-dialog', { state: 'visible' })
    const detailText = await page.locator('.vdev-detail-dialog').innerText()
    for (const label of ['指纹', '健康摘要', '能力', FULL_DEVICE, 'COM12', '复制 ID']) {
      assert.ok(detailText.includes(label), '虚拟设备卡片应包含: ' + label)
    }
    await page.locator('.vdev-detail-dialog .el-dialog__footer button', { hasText: '关闭' }).click()

    // 5) 资源调度占用表复用同一编号/名称组件：12/14 字符宽度
    await page.locator('.el-menu-item', { hasText: '资源调度' }).click()
    await page.waitForSelector('.sched-dev .entity-id', { timeout: 8000 })
    const sched = await page.evaluate(() => {
      const cells = [...document.querySelectorAll('.el-table__body tbody tr:first-child .entity-id')]
      return cells.map((e) => ({ text: e.textContent.trim(), width: e.style.width || '' }))
    })
    assert.ok(sched.some((c) => c.width === '12ch' && c.text.length === 12), '占用表租约编号应固定 12ch: ' + JSON.stringify(sched))
    assert.ok(sched.some((c) => c.width === '14ch' && c.text.length === 14), '占用表设备编号应固定 14ch: ' + JSON.stringify(sched))
    assert.equal(errors.length, 0, '页面脚本错误: ' + errors.join('; '))
    console.log('debug-cards browser layout checks passed')
  } finally {
    await browser.close()
  }
})().catch((e) => { console.error(e); process.exit(1) })