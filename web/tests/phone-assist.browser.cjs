const { chromium, devices } = require('playwright-core')
const assert = require('node:assert/strict')
const path = require('node:path')
const qr = require('qrcode')
const dist = path.resolve(process.env.TRES_TEST_DIST || path.join(__dirname, '../dist'))

;(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME})
  try {
    const page = await browser.newPage({...devices['iPhone 13'],userAgent:devices['iPhone 13'].userAgent + ' MicroMessenger/8.0'})
    page.setDefaultTimeout(6000)
    const sent = []
    const errors = []
    page.on('pageerror', e=>errors.push(e.message))
    await page.route('**/*',route=>{
      const req=route.request(), p=new URL(req.url()).pathname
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
      if(p==='/'||p.startsWith('/assets/'))return route.fulfill({path:path.join(dist,p==='/'?'index.html':p)})
      return route.abort()
    })
    await page.goto('http://tres.test/')
    await page.locator('.scan-open').click()
    const box=page.getByLabel('六位数字码')
    const next=page.locator('.assist .primary')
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
    await page.locator('.assist nav button').first().click()
    await page.getByText('拍照识别二维码').waitFor()
    await page.locator('.assist nav button').last().click()
    assert.equal(await box.inputValue(),'001-234')
    await next.click()
    await page.locator('.match').waitFor()
    assert.deepEqual(sent,['001234'])
    await page.locator('.assist header button').click()
    await page.locator('.scan-open').click()
    await page.locator('.assist nav button').first().click()
    const token='a'.repeat(43)
    const buffer=await qr.toBuffer('http://tres.test/?assist=1#scan='+token,{width:400})
    await page.locator('.assist input[capture]').setInputFiles({name:'code.png',mimeType:'image/png',buffer})
    await page.locator('.match').waitFor()
    assert.deepEqual(sent,['001234',token])
    await page.goto('https://tres.test/')
    await page.locator('.scan-open').click()
    await page.getByText('拍照识别二维码').waitFor()
    assert.equal(await page.locator('.assist nav .on').textContent(),'扫码')
    assert.deepEqual(errors,[])
    console.log('Phone login digit entry, camera fallback and QR recognition OK')
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
