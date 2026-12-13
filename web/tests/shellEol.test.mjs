/**
 * 串口终端行尾归一化 / 回车发送映射
 * 运行：node --test tests/shellEol.test.mjs（cwd=web）
 */
import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  createDisplayEolNormalizer,
  mapEnterKey,
  loadShellEolPrefs,
  saveShellEolPrefs,
  storageKey,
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

describe('localStorage prefs', () => {
  it('按 node_id+slot 读写', () => {
    const store = memStorage()
    saveShellEolPrefs('n1', 2, { display: 'normalize', enter: 'lf' }, store)
    assert.equal(store.getItem(storageKey('n1', 2)), JSON.stringify({ display: 'normalize', enter: 'lf' }))
    assert.deepEqual(loadShellEolPrefs('n1', 2, store), { display: 'normalize', enter: 'lf' })
    assert.deepEqual(loadShellEolPrefs('n1', 1, store), { display: 'auto', enter: 'cr' })
  })

  it('非法值回落默认', () => {
    const store = memStorage({ [storageKey('x', 1)]: '{"display":"nope","enter":"xx"}' })
    assert.deepEqual(loadShellEolPrefs('x', 1, store), { display: 'auto', enter: 'cr' })
  })
})
