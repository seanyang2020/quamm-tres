const { chromium } = require('playwright-core'),
  fs = require('node:fs'),
  path = require('node:path'),
  assert = require('node:assert/strict');
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME });
  try {
    const roots = process.argv.slice(2);
    assert(roots.length, 'Pass web/public and one or more elsb/web directories');
    for (const root of roots)
      for (const html of fs.existsSync(path.join(root, 'elsb.html'))
        ? ['shell.html', 'elsb.html']
        : ['shell.html']) {
        const p = await browser.newPage({ viewport: { width: 1120, height: 680 } });
        const errs = [];
        p.on('pageerror', (e) => {
          console.error(e);
          errs.push(e.message);
        });
        await p.route('http://test:8770/**', async (r) => {
          const name = new URL(r.request().url()).pathname.replace('/static/', '/');
          const f = path.join(root, name);
          if (fs.existsSync(f) && fs.statSync(f).isFile()) {
            if (f.endsWith('serial-review.js'))
              return r.fulfill({
                body:
                  fs.readFileSync(f, 'utf8') +
                  ';const orig=SerialReview.attach;SerialReview.attach=(t,...a)=>{window.t=t;return window.rev=orig(t,...a)}',
                contentType: 'text/javascript',
              });
            return r.fulfill({ path: f });
          }
          return r.fulfill({
            json: name === '/api/ports' ? { ports: [{ com: 'COM99', sn: 'mock', online: true }] } : {},
          });
        });
        await p.addInitScript(() => {
          window.sent = [];
          window.WebSocket = class {
            static OPEN = 1;
            constructor() {
              window.ws = this;
              this.readyState = 1;
              setTimeout(() => {
                this.onopen?.();
                this.onmessage({ data: JSON.stringify({ type: 'state', open: true }) });
              }, 20);
            }
            send(s) {
              sent.push(s);
            }
            close() {}
          };
        });
        await p.goto('http://test:8770/' + html + '?node_id=fake&com=COM99');
        p.setDefaultTimeout(5000);
        await p.waitForFunction(() => window.rev);
        await p.waitForTimeout(300);
        await p.evaluate(() => {
          window.inject = (s) =>
            ws.onmessage({
              data: JSON.stringify(
                document.querySelector('#term')
                  ? { type: 'out', data: s }
                  : { type: 'data', b64: btoa(unescape(encodeURIComponent(s))) },
              ),
            });
          window.text = () => {
            const b = t.buffer.active;
            return Array.from({ length: b.length }, (_, i) => b.getLine(i).translateToString(true)).join(
              '\n',
            );
          };
          inject(
            Array.from({ length: 300 }, (_, i) => 'line ' + i + '\r\n').join('') + '中文 ERROR bad\r\n',
          );
        });
        await p.waitForFunction(() => document.querySelector('.sr-alert'));
        await p.hover('.xterm-screen');
        await p.mouse.wheel(0, -500);
        await p.waitForSelector('.sr-held');
        await p.mouse.wheel(0, 1500);
        await p.waitForSelector('.sr-live');
        await p.mouse.wheel(0, -500);
        await p.waitForSelector('.sr-held');
        const y = await p.evaluate(() => t.buffer.active.viewportY);
        await p.evaluate(() => {
          window.before = sent.length;
          inject('burst\r\n'.repeat(50000) + 'done\r\n');
        });
        await p.waitForTimeout(300);
        assert(
          await p.evaluate(
            (y) => t.buffer.active.viewportY === y && !text().includes('done') && before === sent.length,
            y,
          ),
        );
        await p.keyboard.press('Control+f');
        await p.fill('.sr-bar input', 'ERROR');
        await p.waitForSelector('.sr-active');
        assert.equal(await p.textContent('.sr-bar output'), '1/1');
        await p.click('button[title="正则表达式"]');
        await p.fill('.sr-bar input', 'line 29[0-9]');
        await p.waitForFunction(() => document.querySelector('.sr-bar output').textContent === '1/10');
        await p.click('.sr-held');
        await p.waitForFunction(
          () =>
            t.buffer.active.baseY === 20000 &&
            t.buffer.active
              .getLine(t.buffer.active.baseY + t.buffer.active.cursorY - 1)
              ?.translateToString(true) === 'done',
          null,
          { timeout: 20000 },
        );
        await p.click('.sr-bar button[title^="手动"]');
        await p.evaluate(() => {
          rev.sent();
          inject('locked\r\n');
        });
        await p.waitForTimeout(150);
        assert(await p.evaluate(() => !text().includes('locked')));
        await p.click('.sr-held');
        await p.waitForFunction(() => text().includes('locked'));
        await p.click('button[title^="为后续"]');
        await p.evaluate(() => {
          inject('time');
          inject('mark\r\n');
        });
        await p.waitForFunction(() => /\[\d\d:\d\d:\d\d\.\d{3}\] timemark/.test(text()));
        const dl = p.waitForEvent('download');
        await p.click('button[title^="导出接收"]');
        const file = fs.readFileSync(await (await dl).path(), 'utf8');
        assert.equal(file.match(/burst/g).length, 50000);
        assert.equal(await p.evaluate(() => sent.length === before), true);
        await p.click('.sr-bar button[title^="手动"]');
        await p.evaluate(() => {
          for (let i = 0; i < 145; i++) rev.write('z'.repeat(65536));
        });
        await p.waitForFunction(() =>
          document.querySelector('.sr-warn').textContent.includes('积压截断'),
        );
        if (html === 'elsb.html') {
          await p.evaluate(() => openTab({ com: 'COM98', sn: 'other', online: true }));
          await p.waitForSelector('.pane.show .sr-live');
          await p.evaluate(() => inject('other port\r\n'));
          await p.waitForFunction(() => text().includes('other port'));
          await p.evaluate(() => activate('COM99'));
          await p.waitForSelector('.pane.show .sr-held');
          assert.equal(await p.locator('.sr-bar').count(), 2);
        }
        assert.deepEqual(errs, []);
        console.log(root, html, 'OK', file.length);
        await p.close();
      }
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
