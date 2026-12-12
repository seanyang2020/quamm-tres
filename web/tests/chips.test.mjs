/**
 * 1.2.8 机型 chips：排序分数 / 折叠数量 / 选中上提 / 点击计数
 * 运行：node --test tests/chips.test.mjs（cwd=web）
 */
import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  CHIP_VISIBLE_MAX,
  CHIP_USE_KEY,
  chipScore,
  sortProductsByChipScore,
  foldProductChips,
  bumpChipUse,
  loadChipUse,
  toChipItem,
} from '../src/productChips.js'

function memStorage(seed = {}) {
  const map = new Map(Object.entries(seed))
  return {
    getItem(k) { return map.has(k) ? map.get(k) : null },
    setItem(k, v) { map.set(k, String(v)) },
    removeItem(k) { map.delete(k) },
    _map: map,
  }
}

const sample = [
  { type_code: 'alpha', available: 2, leased: 0, occupied: 0, total: 2 },
  { type_code: 'bravo', available: 1, leased: 3, occupied: 1, total: 5 },
  { type_code: 'charlie', available: 0, leased: 0, occupied: 2, total: 4 },
  { type_code: 'delta', available: 5, leased: 0, occupied: 0, total: 5 },
  { type_code: 'echo', available: 1, leased: 1, occupied: 0, total: 3 },
  { type_code: 'foxtrot', available: 0, leased: 0, occupied: 0, total: 1 },
  { type_code: 'golf', available: 3, leased: 2, occupied: 2, total: 8 },
]

describe('chipScore / sort', () => {
  it('score = (leased+occupied)*3 + total + 2*clicks', () => {
    // bravo: (3+1)*3 + 5 = 17
    assert.equal(chipScore(sample[1], {}), 17)
    // bravo with 2 clicks: 17 + 4 = 21
    assert.equal(chipScore(sample[1], { bravo: 2 }), 21)
  })

  it('sorts by score desc, then total desc, then type_code asc', () => {
    // golf: (2+2)*3+8=20; bravo:17; charlie:(0+2)*3+4=10; echo:(1+0)*3+3=6;
    // delta:5; alpha:2; foxtrot:1
    const ordered = sortProductsByChipScore(sample, {}).map((p) => p.type_code)
    assert.deepEqual(ordered, ['golf', 'bravo', 'charlie', 'echo', 'delta', 'alpha', 'foxtrot'])
  })

  it('click weight can reorder ties / near scores', () => {
    const a = { type_code: 'a', leased: 0, occupied: 0, total: 10 }
    const b = { type_code: 'b', leased: 0, occupied: 0, total: 10 }
    // same score → type_code asc → a before b
    assert.deepEqual(sortProductsByChipScore([b, a], {}).map((p) => p.type_code), ['a', 'b'])
    // +2 clicks on b → b first
    assert.deepEqual(
      sortProductsByChipScore([a, b], { b: 1 }).map((p) => p.type_code),
      ['b', 'a'],
    )
  })
})

describe('foldProductChips', () => {
  it('CHIP_VISIBLE_MAX is 7 and first chip is 全部', () => {
    assert.equal(CHIP_VISIBLE_MAX, 7)
    const { visible, overflow } = foldProductChips(sample, null, {})
    assert.equal(visible.length, 7) // 全部 + 6 types
    assert.equal(visible[0].type, null)
    assert.equal(visible[0].label, '全部')
    assert.equal(overflow.length, sample.length - 6)
  })

  it('promotes selected type from overflow into visible', () => {
    const { visible: before, overflow: beforeOv } = foldProductChips(sample, null, {})
    const buried = beforeOv[beforeOv.length - 1]
    assert.ok(buried, 'need an overflow item')
    assert.ok(!before.some((c) => c.type === buried.type))

    const { visible, overflow } = foldProductChips(sample, buried.type, {})
    assert.ok(visible.some((c) => c.type === buried.type), 'selected must be visible')
    assert.ok(!overflow.some((c) => c.type === buried.type), 'selected must leave overflow')
    assert.equal(visible.length, 7)
    assert.equal(visible[0].type, null)
  })
})

describe('bumpChipUse', () => {
  it('accumulates click counts in localStorage', () => {
    const store = memStorage()
    let counts = bumpChipUse('bravo', store)
    assert.equal(counts.bravo, 1)
    counts = bumpChipUse('bravo', store)
    assert.equal(counts.bravo, 2)
    counts = bumpChipUse('golf', store)
    assert.equal(counts.golf, 1)
    assert.equal(counts.bravo, 2)
    const raw = JSON.parse(store.getItem(CHIP_USE_KEY))
    assert.deepEqual(raw, { bravo: 2, golf: 1 })
    assert.deepEqual(loadChipUse(store), { bravo: 2, golf: 1 })
  })
})

describe('toChipItem 文案（1.2.17）', () => {
  it('显示 可用/总数，不再出现「x/0」的误解', () => {
    const chip = toChipItem({ type_code: 'framex', available: 9, leased: 0, occupied: 0, total: 13 })
    assert.equal(chip.label, 'framex 9/13')
    assert.match(chip.tooltip, /总数 13/)
    assert.match(chip.tooltip, /可用 9/)
    assert.match(chip.tooltip, /在租 0/)
  })

  it('有在租/占用时才追加尾巴', () => {
    const idle = toChipItem({ type_code: 'alpha', available: 2, leased: 0, occupied: 0, total: 2 })
    assert.equal(idle.label, 'alpha 2/2')
    const busy = toChipItem({ type_code: 'bravo', available: 1, leased: 3, occupied: 1, total: 5 })
    assert.equal(busy.label, 'bravo 1/5 ·租3/占1')
  })
})
