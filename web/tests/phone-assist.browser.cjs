const { chromium, devices } = require('playwright-core')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const qr = require('qrcode')
const dist = path.resolve(process.env.TRES_TEST_DIST || path.join(__dirname, '../dist'))
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png', '.woff2': 'font/woff2' }

function apiPath(pathname) {
  return pathname.replace(/^\/tres201(?=\/)/, '') || pathname
}

;(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME})
  try {
    const page = await browser.newPage({...devices['iPhone 13'],userAgent:devices['iPhone 13'].userAgent + ' MicroMessenger/8.0'})
    page.setDefaultTimeout(6000)
    const sent = []
    const errors = []
    page.on('pageerror', e=>errors.push(e.message))
    await page.route('**/*',route=>{
      const req=route.request(), url=new URL(req.url()), p=apiPath(url.pathname)
      if(p==='/api/auth/assist/scan'){
        sent.push(req.postDataJSON().value)
        return route.fulfill({json:{id:'test',client:'Desktop',check:'007',ttl:120}})
      }
      if(p.startsWith('/api/')) return route.fulfill({json:({
        '/api/auth/setup-status':{needs_setup:false},
        '/api/auth/me':{email:'test@example.org',role:'user'},
        '/api/version':{version:'test'},
        '/api/dashboard':{}
      })[p]||[]})
      const rel = url.pathname === '/' || url.pathname === '/tres201' || url.pathname === '/tres201/'
        ? 'index.html'
        : url.pathname.replace(/^\/tres201\//, '').replace(/^\//, '')
      const file = path.join(dist, rel)
      if (fs.existsSync(file) && fs.statSync(file).isFile()) {
        return route.fulfill({ contentType: mime[path.extname(file)] || 'application/octet-stream', body: fs.readFileSync(file) })
      }
      return route.abort()
    })

    async function openAssist() {
      await page.locator('.scan-open').click()
      await page.locator('.assist').waitFor({state:'visible'})
    }
    async function assertHttpNumberOnly() {
      await page.getByLabel('六位数字码').waitFor()
      assert.equal(await page.locator('.assist nav').count(), 0)
      assert.equal(await page.getByRole('button', {name:'扫码', exact:true}).count(), 0)
      assert.equal(await page.getByText('当前连接不支持实时扫码').count(), 0)
      assert.equal(await page.getByText('重试实时扫码').count(), 0)
      assert.equal(await page.getByText('拍照识别二维码').count(), 1)
      assert.equal(await page.getByText('从相册识别').count(), 1)
      assert.equal(await page.evaluate(() => window.isSecureContext), false)
    }

    await page.goto('http://tres.test/')
    await openAssist()
    await assertHttpNumberOnly()
    const box=page.getByLabel('六位数字码')
    const next=page.locator('.assist form .primary')
    await box.pressSequentially('012345')
    assert.equal(await box.inputValue(),'012345')
    assert.ok(await next.isEnabled())
    await box.fill('')
    await box.dispatchEvent('compositionstart')
    await box.evaluate(el => {
      el.value='０'
      el.dispatchEvent(new InputEvent('input', {bubbles:true, isComposing:true}))
      el.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}))
    })
    await box.pressSequentially('12345')
    assert.equal(await box.inputValue(),'０12345')
    assert.ok(await next.isEnabled())
    await box.fill('０１２ ３４５')
    assert.ok(await next.isEnabled())
    await box.fill('1234567')
    assert.ok(await next.isDisabled())
    await box.fill('001-234')
    await next.click()
    await page.locator('.match').waitFor()
    assert.deepEqual(sent,['001234'])
    await page.locator('.assist header button').click()

    const token='a'.repeat(43)
    const buffer=await qr.toBuffer('http://tres.test/?assist=1#scan='+token,{width:400})
    await openAssist()
    await assertHttpNumberOnly()
    await page.locator('.assist input[capture]').setInputFiles({name:'code.png',mimeType:'image/png',buffer})
    await page.locator('.match').waitFor()
    assert.deepEqual(sent,['001234',token])
    await page.locator('.assist header button').click()

    await openAssist()
    await page.locator('.assist input[type=file]:not([capture])').setInputFiles({name:'album.png',mimeType:'image/png',buffer})
    await page.locator('.match').waitFor()
    assert.deepEqual(sent,['001234',token,token])
    await page.locator('.assist header button').click()

    await page.goto('http://tres.test/?assist=1#scan='+token)
    await page.locator('.match').waitFor()
    assert.deepEqual(sent,['001234',token,token,token])
    await page.locator('.assist header button').click()

    await page.goto('http://tres.test/tres201/')
    await openAssist()
    await assertHttpNumberOnly()
    await box.fill('001234')
    await next.click()
    await page.locator('.match').waitFor()
    assert.deepEqual(sent,['001234',token,token,token,'001234'])
    await page.locator('.assist header button').click()

    await page.goto('https://tres.test/')
    await openAssist()
    assert.equal(await page.evaluate(() => window.isSecureContext), true)
    assert.equal(await page.evaluate(() => !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia)), true)
    await page.getByText('拍照识别二维码').waitFor()
    assert.equal(await page.locator('.assist nav').count(), 1)
    assert.equal(await page.getByRole('button', {name:'扫码', exact:true}).count(), 1)
    assert.equal(await page.locator('.assist nav .on').textContent(),'扫码')
    assert.equal(await page.getByText('当前连接不支持实时扫码').count(), 0)
    assert.equal(await page.getByText('无法打开相机。请检查相机权限，或拍照、从相册选择二维码。').count(), 1)
    assert.equal(await page.getByText('重试实时扫码').count(), 1)
    await page.locator('.assist input[capture]').setInputFiles({name:'https-code.png',mimeType:'image/png',buffer:await qr.toBuffer('https://tres.test/?assist=1#scan='+token,{width:400})})
    await page.locator('.match').waitFor()
    assert.deepEqual(sent,['001234',token,token,token,'001234',token])
    await page.locator('.assist header button').click()
    await openAssist()
    await page.locator('.assist nav button').last().click()
    await page.getByLabel('六位数字码').waitFor()
    assert.equal(await page.locator('.assist nav .on').textContent(),'数字码')
    assert.deepEqual(errors,[])
    console.log('Phone login digit entry, HTTP number-only, HTTPS camera fallback and QR recognition OK')
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
