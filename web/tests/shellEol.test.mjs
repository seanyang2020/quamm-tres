/**
 * 串口终端行尾归一化 / 回车发送 / 端侧 prefs 钩子
 * 运行：node --test tests/shellEol.test.mjs（cwd=web）
 */
import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  createDisplayEolNormalizer,
  mapEnterKey,
  loadShellEolPrefs,
  saveShellEolPrefs,
  parseNewlinePrefs,
  resolveNlApiUrl,
  fetchNewlinePrefs,
  putNewlinePrefs,
  storageKey,
  DEFAULT_PREFS,
} from '../src/shellEol.js'

function memStorage(seed = {}) {
  const map = new Map(Object.entries(seed))
  return {
    getItem(k) { return map.has(k) ? map.get(k) : null },
    setItem(k, v) { map.set(k, String(v)) },
    removeItem(k) { map.delete(k) },
    _map: map,
  }
}

describe('auto 模式（对齐旧 convertEol:true）', () => {
  it('裸 LF → CRLF', () => {
    const n = createDisplayEolNormalizer('auto')
    assert.equal(n.push('a\nb'), 'a\r\nb')
  })

  it('裸 CR 保持（进度条可用）', () => {
    const n = createDisplayEolNormalizer('auto')
    assert.equal(n.push('prog\r100%'), 'prog\r100%')
  })

  it('CRLF 原样', () => {
    const n = createDisplayEolNormalizer('auto')
    assert.equal(n.push('a\r\nb'), 'a\r\nb')
  })

  it('连续空行 LF', () => {
    const n = createDisplayEolNormalizer('auto')
    assert.equal(n.push('\n\n'), '\r\n\r\n')
  })

  it('连续空行 CRLF', () => {
    const n = createDisplayEolNormalizer('auto')
    assert.equal(n.push('\r\n\r\n'), '\r\n\r\n')
  })
})

describe('normalize 全归一', () => {
  it('裸 CR → CRLF', () => {
    const n = createDisplayEolNormalizer('normalize')
    assert.equal(n.push('a\rb'), 'a\r\nb')
  })

  it('裸 LF → CRLF', () => {
    const n = createDisplayEolNormalizer('normalize')
    assert.equal(n.push('a\nb'), 'a\r\nb')
  })

  it('CRLF → CRLF', () => {
    const n = createDisplayEolNormalizer('normalize')
    assert.equal(n.push('a\r\nb'), 'a\r\nb')
  })

  it('混合行尾统一', () => {
    const n = createDisplayEolNormalizer('normalize')
    assert.equal(n.push('a\rb\nc\r\nd'), 'a\r\nb\r\nc\r\nd')
  })
})

describe('raw 原样', () => {
  it('完全透传', () => {
    const n = createDisplayEolNormalizer('raw')
    assert.equal(n.push('a\rb\nc\r\nd'), 'a\rb\nc\r\nd')
  })
})

describe('CRLF 跨 chunk', () => {
  it('auto：上一块以 CR 结尾，下一块以 LF 开头 → 一个 CRLF', () => {
    const n = createDisplayEolNormalizer('auto')
    assert.equal(n.push('hello\r'), 'hello')
    assert.equal(n.hasPendingCR(), true)
    assert.equal(n.push('\nworld'), '\r\nworld')
    assert.equal(n.hasPendingCR(), false)
  })

  it('normalize：跨 chunk CRLF 不拆成两行', () => {
    const n = createDisplayEolNormalizer('normalize')
    assert.equal(n.push('x\r'), 'x')
    assert.equal(n.push('\ny'), '\r\ny')
  })

  it('auto：上一块末尾裸 CR，下一块非 LF → 输出裸 CR', () => {
    const n = createDisplayEolNormalizer('auto')
    assert.equal(n.push('a\r'), 'a')
    assert.equal(n.push('b'), '\rb')
  })

  it('normalize：上一块末尾裸 CR，下一块非 LF → 输出 CRLF', () => {
    const n = createDisplayEolNormalizer('normalize')
    assert.equal(n.push('a\r'), 'a')
    assert.equal(n.push('b'), '\r\nb')
  })
})

describe('\\x1b 序列不误伤', () => {
  it('CSI 着色序列中的字节保持原样', () => {
    const n = createDisplayEolNormalizer('normalize')
    const s = '\x1b[31mred\x1b[0m\n\x1b[32mgreen\x1b[0m'
    assert.equal(n.push(s), '\x1b[31mred\x1b[0m\r\n\x1b[32mgreen\x1b[0m')
  })

  it('auto 也不改 ESC 内容', () => {
    const n = createDisplayEolNormalizer('auto')
    const s = '\x1b[2J\x1b[Hhello\r\n'
    assert.equal(n.push(s), '\x1b[2J\x1b[Hhello\r\n')
  })
})

describe('mapEnterKey', () => {
  it('仅映射单独的 \\r', () => {
    assert.equal(mapEnterKey('\r', 'cr'), '\r')
    assert.equal(mapEnterKey('\r', 'lf'), '\n')
    assert.equal(mapEnterKey('\r', 'crlf'), '\r\n')
  })

  it('其它按键原样（含 Backspace / 粘贴多字节）', () => {
    assert.equal(mapEnterKey('\u007f', 'lf'), '\u007f')
    assert.equal(mapEnterKey('a', 'crlf'), 'a')
    assert.equal(mapEnterKey('line\r\n', 'lf'), 'line\r\n')
  })
})

describe('parseNewlinePrefs / localStorage 缓存', () => {
  it('字段名为 display_newline / enter_newline', () => {
    assert.deepEqual(
      parseNewlinePrefs({ display_newline: 'normalize', enter_newline: 'lf' }),
      { display_newline: 'normalize', enter_newline: 'lf' },
    )
  })

  it('兼容旧缓存 display/enter', () => {
    assert.deepEqual(
      parseNewlinePrefs({ display: 'raw', enter: 'crlf' }),
      { display_newline: 'raw', enter_newline: 'crlf' },
    )
  })

  it('默认值 auto/cr', () => {
    assert.deepEqual(parseNewlinePrefs(null), DEFAULT_PREFS)
    assert.deepEqual(parseNewlinePrefs({}), DEFAULT_PREFS)
  })

  it('按 node_id+slot 读写缓存', () => {
    const store = memStorage()
    saveShellEolPrefs('n1', 2, { display_newline: 'normalize', enter_newline: 'lf' }, store)
    assert.equal(
      store.getItem(storageKey('n1', 2)),
      JSON.stringify({ display_newline: 'normalize', enter_newline: 'lf' }),
    )
    assert.deepEqual(loadShellEolPrefs('n1', 2, store), {
      display_newline: 'normalize',
      enter_newline: 'lf',
    })
    assert.deepEqual(loadShellEolPrefs('n1', 1, store), DEFAULT_PREFS)
  })

  it('非法值回落默认', () => {
    const store = memStorage({
      [storageKey('x', 1)]: '{"display_newline":"nope","enter_newline":"xx"}',
    })
    assert.deepEqual(loadShellEolPrefs('x', 1, store), DEFAULT_PREFS)
  })
})

describe('resolveNlApiUrl', () => {
  const loc = { origin: 'http://host', pathname: '/tres201/shell.html' }
  const appUrl = (path, pathname) => {
    const base = pathname.endsWith('/') ? pathname : pathname.replace(/[^/]+$/, '')
    return base + String(path).replace(/^\//, '')
  }

  it('绝对 URL 原样', () => {
    assert.equal(
      resolveNlApiUrl('https://x/y', loc, appUrl),
      'https://x/y',
    )
  })

  it('绝对 path 拼 origin（调用方自带挂载前缀）', () => {
    assert.equal(
      resolveNlApiUrl('/tres201/api/wirelog/nodes/n/ports/1/shell-newline', loc, appUrl),
      'http://host/tres201/api/wirelog/nodes/n/ports/1/shell-newline',
    )
  })

  it('相对 path 走 appBase', () => {
    assert.equal(
      resolveNlApiUrl('api/wirelog/nodes/n/ports/1/shell-newline', loc, appUrl),
      'http://host/tres201/api/wirelog/nodes/n/ports/1/shell-newline',
    )
  })

  it('空串 → 空', () => {
    assert.equal(resolveNlApiUrl('', loc, appUrl), '')
    assert.equal(resolveNlApiUrl(null, loc, appUrl), '')
  })
})

describe('fetchNewlinePrefs / putNewlinePrefs', () => {
  it('GET 成功解析端侧字段', async () => {
    const calls = []
    const fakeFetch = async (url, init) => {
      calls.push({ url, init })
      return {
        ok: true,
        status: 200,
        async json() {
          return { display_newline: 'normalize', enter_newline: 'crlf' }
        },
      }
    }
    const res = await fetchNewlinePrefs('http://h/api/nl', { fetch: fakeFetch, timeoutMs: 1000 })
    assert.equal(res.ok, true)
    assert.deepEqual(res.prefs, { display_newline: 'normalize', enter_newline: 'crlf' })
    assert.equal(calls[0].init.method, 'GET')
    assert.equal(calls[0].init.credentials, 'same-origin')
  })

  it('GET 404 静默失败', async () => {
    const fakeFetch = async () => ({ ok: false, status: 404, async json() { return {} } })
    const res = await fetchNewlinePrefs('http://h/api/nl', { fetch: fakeFetch })
    assert.equal(res.ok, false)
    assert.equal(res.status, 404)
  })

  it('GET 超时/抛错 → network', async () => {
    const fakeFetch = async () => { throw new Error('abort') }
    const res = await fetchNewlinePrefs('http://h/api/nl', { fetch: fakeFetch })
    assert.equal(res.ok, false)
    assert.equal(res.reason, 'network')
  })

  it('PUT 仅发送两字段且不回传 token', async () => {
    const calls = []
    const fakeFetch = async (url, init) => {
      calls.push({ url, init })
      return { ok: true, status: 200, async json() { return {} } }
    }
    const res = await putNewlinePrefs(
      'http://h/api/nl',
      { display_newline: 'raw', enter_newline: 'lf', token: 'secret' },
      { fetch: fakeFetch },
    )
    assert.equal(res.ok, true)
    assert.equal(calls[0].init.method, 'PUT')
    assert.deepEqual(JSON.parse(calls[0].init.body), {
      display_newline: 'raw',
      enter_newline: 'lf',
    })
  })

  it('PUT 失败不抛错', async () => {
    const fakeFetch = async () => ({ ok: false, status: 503, async json() { return {} } })
    const res = await putNewlinePrefs('http://h/api/nl', DEFAULT_PREFS, { fetch: fakeFetch })
    assert.equal(res.ok, false)
    assert.equal(res.status, 503)
  })

  it('无 url → ok:false', async () => {
    assert.equal((await fetchNewlinePrefs('')).ok, false)
    assert.equal((await putNewlinePrefs('', DEFAULT_PREFS)).ok, false)
  })
})
