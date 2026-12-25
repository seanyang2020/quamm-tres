const { chromium } = require('playwright-core')
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')

// 浏览器回归：虚拟设备列表卡片保持紧凑等高、编号统一；点击设备 ID 进入设备卡片后才展示可操作能力卡片
// （PowerCom 状态/开关、TCP COM 浏览器打开）。
// 运行：NODE_PATH=<含 playwright-core 的 node_modules> CHROME=/bin/google-chrome node web/tests/debug-cards.browser.cjs
const dist = process.env.TRES_TEST_DIST || path.resolve(__dirname, '../dist')
const FULL_DEVICE = 'DBG-0123456789abcdef0123'
const FULL_LEASE = 'DL-abcdef0123456789abcd'
const cards = [
  {
    device_id: FULL_DEVICE, lease_id: FULL_LEASE,
    name: 'QUAMING-53 · COM12 · 1 路电源 · 55d10 很长的虚拟设备名称用于验证截断',
    owned: true, owns_device: true, state: 'GRANTED', origin: 'web', source: 'tres', product: 'QM102V',
    purpose: '很长的用途说明用于验证单行截断与悬浮提示', device_expires_at: '2027-01-01T00:00:00Z',
    remaining_seconds: 1800,
    serial_channels: [{ resource_id: 'r1', kind: 'tcp-com', node_id: 'n1', node_name: 'QUAMING-53', key: 'COM12', com: 'COM12', slot: 1, endpoint: 'tcp://172.16.10.53:7001', baud: 115200, role: 'main', access: 'control' }],
    power_channels: [{ resource_id: 'r2', kind: 'powercom', node_id: 'n1', node_name: 'QUAMING-53', key: 'relay:CH1', power_dev: 'relay', channel: 1, access: 'control' }],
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
    device_id: 'DBG-eeeeeeeeeeeeeeeeeeee', name: '管理员查看的未占用虚拟设备', owned: false, owns_device: false,
    state: 'IDLE', source: 'tres', product: 'QM102V', purpose: '未占用时也应可直接查询并操作电源',
    device_expires_at: '2027-01-01T00:00:00Z', remaining_seconds: 1800, serial_channels: [],
    power_channels: [{ resource_id: 'r5', kind: 'powercom', node_id: 'n5', node_name: 'QUAMING-54', key: 'power_com18:CH4', power_dev: 'power_com18', channel: 4, access: 'control' }],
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
    const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } })
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', (e) => errors.push(e.message))
    const powerCalls = []
    const consoleQueries = []
    const shellHeads = []
    let powerState = 'off'
    const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.woff2': 'font/woff2' }
    await context.route('**/*', async (route) => {
      const req = route.request()
      const url = new URL(req.url())
      if (url.hostname === 'hub.test') {
        return route.fulfill({ contentType: 'text/html', body: '<html><body>hub console</body></html>' })
      }
      const apiPath = url.pathname.replace(/^\/tres201(?=\/)/, '') || url.pathname
      if (apiPath === '/api/debug/power' && req.method() === 'POST') {
        const body = JSON.parse(req.postData() || '{}')
        powerCalls.push(body)
        if (body.action === 'power_query') return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, state: powerState }) })
        if (body.action === 'power_on') { powerState = 'on'; return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, state: 'on' }) }) }
        if (body.action === 'power_off') { powerState = 'off'; return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, state: 'off' }) }) }
        powerState = 'on'
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, state: 'on' }) })
      }
      if (apiPath === '/api/comres/console-url') {
        consoleQueries.push(url.search)
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ node_id: 'n1', slot: 1, url: 'http://hub.test:8787/#t=test' }) })
      }
      if (apiPath.startsWith('/api/')) {
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify(api(apiPath)) })
      }
      if (url.pathname === '/shell.html' || url.pathname === '/tres201/shell.html') {
        if (req.method() === 'HEAD') shellHeads.push(url.pathname + url.search)
      }
      let rel = url.pathname === '/' || url.pathname === '/tres201' || url.pathname === '/tres201/'
        ? 'index.html'
        : url.pathname.replace(/^\/tres201\//, '').replace(/^\//, '')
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

    // 1) 列表卡片保持紧凑：不展示能力卡片；卡片等高对齐
    const firstCard = page.locator('.devices article').first()
    assert.equal(await firstCard.locator('.card-cap').count(), 0, '虚拟设备列表卡片不应展示能力卡片')
    assert.ok((await firstCard.innerText()).includes('1 路串口 · 1 路电源'), '列表卡片保留能力数量摘要')
    const boxes = await page.locator('.devices article').evaluateAll((els) => els.map((el) => {
      const r = el.getBoundingClientRect()
      return { w: r.width, h: r.height }
    }))
    assert.equal(boxes.length, cards.length)
    for (const b of boxes) {
      assert.ok(Math.abs(b.w - boxes[0].w) <= 1, '卡片宽度应一致: ' + JSON.stringify(boxes))
    }
    // 列表卡片按内容自适应高度，避免等高拉伸造成资源详情下方大片空白
    const gaps = await page.locator('.devices article').evaluateAll((els) => els.map((el) => {
      const box = el.getBoundingClientRect()
      const acts = el.querySelector('.card-actions')
      return acts ? Math.round(box.bottom - acts.getBoundingClientRect().bottom) : 0
    }))
    for (const gap of gaps) {
      assert.ok(gap <= 24, '卡片操作区下方不应出现大片空白: ' + JSON.stringify(gaps))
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

    // 3) 悬浮显示完整编号 + 复制入口：必须持续停留满 1 秒才显示，提前移开不显示
    const idCell = page.locator('.devices article .card-id-row .entity-id').first()
    await idCell.hover()
    await page.waitForTimeout(600)
    const earlyTips = (await page.locator('.el-popper:visible').allTextContents()).join(' ')
    assert.ok(!earlyTips.includes(FULL_DEVICE), '悬浮不足 1 秒不应显示设备编号提示')
    await page.waitForFunction((deviceId) => {
      const tips = [...document.querySelectorAll('.el-popper')]
        .filter((el) => el.getClientRects().length && getComputedStyle(el).display !== 'none')
        .map((el) => el.textContent || '')
        .join(' ')
      return tips.includes(deviceId)
    }, FULL_DEVICE, { timeout: 2500 })
    const tipText = (await page.locator('.el-popper:visible').allTextContents()).join(' ')
    assert.ok(tipText.includes(FULL_DEVICE), '停留满 1 秒后应显示完整设备编号')
    assert.ok(tipText.includes('复制'), '悬浮提示应保留复制入口')
    // 提前移开：不足 1 秒离开后等待一段时间也不能补弹
    await page.mouse.move(5, 5)
    await page.waitForTimeout(400)
    await idCell.hover()
    await page.waitForTimeout(500)
    await page.mouse.move(5, 5)
    await page.waitForTimeout(800)
    const abortedTips = (await page.locator('.el-popper:visible').allTextContents()).join(' ')
    assert.ok(!abortedTips.includes(FULL_DEVICE), '悬浮不足 1 秒离开后不应显示提示')

    // 3b) 原生 title 悬浮提示同样延迟 1 秒；提前离开不显示，离开后恢复 title
    const purpose = firstCard.locator('.card-purpose')
    const originalTitle = await purpose.getAttribute('title')
    assert.ok(originalTitle && originalTitle.length > 0, '卡片用途应带有原生 title')
    await purpose.hover()
    await page.waitForTimeout(650)
    assert.equal(await page.locator('.delayed-native-tip:visible').count(), 0, '原生 title 悬浮不足 1 秒不应显示')
    await page.waitForSelector('.delayed-native-tip:visible', { timeout: 1500 })
    assert.ok((await page.locator('.delayed-native-tip').innerText()).includes('很长的用途说明'), '原生 title 满 1 秒后应显示提示')
    await page.mouse.move(5, 5)
    await page.waitForTimeout(200)
    assert.equal(await purpose.getAttribute('title'), originalTitle, '离开后应恢复原生 title 属性')
    await purpose.hover()
    await page.waitForTimeout(500)
    await page.mouse.move(5, 5)
    await page.waitForTimeout(800)
    assert.equal(await page.locator('.delayed-native-tip:visible').count(), 0, '原生 title 提前移开不应显示')

    // 4) 点击设备 ID 进入设备卡片：能力卡片在设备卡片内展示且可操作
    await firstCard.locator('.card-id-row .entity-id').click()
    await page.waitForSelector('.vdev-detail-dialog', { state: 'visible' })
    const dlg = page.locator('.vdev-detail-dialog')
    await dlg.locator('.card-cap').first().waitFor()
    const detailText = await dlg.innerText()
    for (const label of ['指纹', '健康摘要', '能力', FULL_DEVICE, 'COM12', '浏览器打开', '复制 ID']) {
      assert.ok(detailText.includes(label), '设备卡片应包含: ' + label)
    }
    const caps = await dlg.locator('.card-cap').allInnerTexts()
    assert.equal(caps.length, 2, '设备卡片应展示 2 项能力: ' + JSON.stringify(caps))
    assert.ok(caps.some((t) => t.includes('串口') && t.includes('COM12') && t.includes('115200') && t.includes('浏览器打开')), '串口能力卡: ' + JSON.stringify(caps))
    assert.ok(caps.some((t) => t.includes('电源') && t.includes('CH1') && t.includes('开') && t.includes('关') && t.includes('重启')), '电源能力卡: ' + JSON.stringify(caps))

    // 4b) PowerCom 打开设备卡片时自动查询状态（off -> 关），并可实际操作（开 -> 开）
    await dlg.locator('.card-cap--power .card-cap-state', { hasText: '关' }).waitFor({ timeout: 5000 })
    assert.ok(powerCalls.some((c) => c.action === 'power_query' && c.device_id === FULL_DEVICE && c.resource_id === 'r2'), '应通过设备查询电源状态: ' + JSON.stringify(powerCalls))
    await dlg.locator('.card-cap--power button', { hasText: '开' }).click()
    await dlg.locator('.card-cap--power .card-cap-state', { hasText: '开' }).waitFor({ timeout: 5000 })
    const onCall = powerCalls.find((c) => c.action === 'power_on')
    assert.ok(onCall, '应调用 power_on: ' + JSON.stringify(powerCalls))
    assert.equal(onCall.confirm, true)
    assert.equal(onCall.device_id, FULL_DEVICE)
    assert.equal(onCall.resource_id, 'r2')

    // 4c) TCP COM 浏览器打开：与 COMRes 相同，打开 TRES shell.html?node_id=&slot=
    const popupPromise = context.waitForEvent('page')
    await dlg.locator('.card-cap:not(.card-cap--power) button', { hasText: '浏览器打开' }).click()
    const popup = await popupPromise
    await popup.waitForURL(/\/shell\.html\?/, { timeout: 5000 })
    const opened = new URL(popup.url())
    assert.equal(opened.pathname, '/shell.html')
    assert.equal(opened.searchParams.get('node_id'), 'n1')
    assert.equal(opened.searchParams.get('slot'), '1')
    assert.equal(opened.searchParams.get('name'), 'COM12')
    assert.equal(opened.searchParams.get('tty'), 'COM12')
    assert.equal(opened.searchParams.get('baud'), '115200')
    assert.equal(opened.searchParams.get('nl_api'), 'api/wirelog/nodes/n1/ports/1/shell-newline')
    assert.deepEqual(consoleQueries, [], '浏览器打开不应再请求 /api/comres/console-url: ' + JSON.stringify(consoleQueries))
    assert.ok(shellHeads.some((q) => q.startsWith('/shell.html?') && q.includes('node_id=n1') && q.includes('slot=1')), '应探活 TRES shell.html: ' + JSON.stringify(shellHeads))
    await popup.close()
    await dlg.locator('.el-dialog__footer button', { hasText: '关闭' }).click()

    // 4c-sub) 子路径部署时 shell.html 仍落在 /tres201/ 下
    await page.goto('http://tres.test/tres201/#/devices')
    await page.waitForSelector('.cat-card')
    await page.locator('.cat-card', { hasText: '虚拟设备' }).click()
    await page.waitForSelector('.devices article')
    const subCard = page.locator('.devices article').first()
    await subCard.locator('.card-id-row .entity-id').click()
    await page.waitForSelector('.vdev-detail-dialog', { state: 'visible' })
    const subDlg = page.locator('.vdev-detail-dialog')
    const subPopupPromise = context.waitForEvent('page')
    await subDlg.locator('.card-cap:not(.card-cap--power) button', { hasText: '浏览器打开' }).click()
    const subPopup = await subPopupPromise
    await subPopup.waitForURL(/\/tres201\/shell\.html\?/, { timeout: 5000 })
    const subOpened = new URL(subPopup.url())
    assert.equal(subOpened.pathname, '/tres201/shell.html')
    assert.equal(subOpened.searchParams.get('node_id'), 'n1')
    assert.equal(subOpened.searchParams.get('slot'), '1')
    assert.deepEqual(consoleQueries, [])
    await subPopup.close()
    await subDlg.locator('.el-dialog__footer button', { hasText: '关闭' }).click()

    // 4d) 未占用虚拟设备（管理员查看他人设备）也能直接查询并操作 PowerCom，不依赖调试租约
    powerState = "off"
    const idleCard = page.locator('.devices article', { hasText: '管理员查看的未占用虚拟设备' }).first()
    await idleCard.locator('.card-id-row .entity-id').click()
    await page.waitForSelector('.vdev-detail-dialog', { state: 'visible' })
    const idleDlg = page.locator('.vdev-detail-dialog')
    await idleDlg.locator('.card-cap--power .card-cap-state', { hasText: '关' }).waitFor({ timeout: 5000 })
    const idleQuery = powerCalls.find((c) => c.action === 'power_query' && c.device_id === 'DBG-eeeeeeeeeeeeeeeeeeee')
    assert.ok(idleQuery, '未占用设备应以 device_id 查询电源: ' + JSON.stringify(powerCalls))
    assert.ok(!idleQuery.lease_id, '未占用设备没有租约，不应传 lease_id')
    const idleOffBtn = idleDlg.locator('.card-cap--power button', { hasText: '开' })
    assert.equal(await idleOffBtn.isDisabled(), false, '未占用设备的电源开按钮应可操作')
    await idleOffBtn.click()
    await idleDlg.locator('.card-cap--power .card-cap-state', { hasText: '开' }).waitFor({ timeout: 5000 })
    const idleOn = powerCalls.find((c) => c.action === 'power_on' && c.device_id === 'DBG-eeeeeeeeeeeeeeeeeeee')
    assert.ok(idleOn, '未占用设备应能实际执行 power_on: ' + JSON.stringify(powerCalls))
    assert.equal(idleOn.confirm, true)
    await idleDlg.locator('.el-dialog__footer button', { hasText: '关闭' }).click()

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