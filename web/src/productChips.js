/**
 * 设备中心顶部机型 chips：频度排序 + 折叠（1.2.8）。
 * 纯函数，供 App.vue 与 node --test 共用。
 */

export const CHIP_VISIBLE_MAX = 7
export const CHIP_USE_KEY = 'tres.chipUse'

/** score = (leased + occupied) * 3 + total + 2 * clickCount */
export function chipScore(product, useCounts = {}) {
  if (!product) return 0
  const leased = Number(product.leased) || 0
  const occupied = Number(product.occupied) || 0
  const total = Number(product.total) || 0
  const code = String(product.type_code || '')
  const clicks = Number(useCounts[code]) || 0
  return (leased + occupied) * 3 + total + 2 * clicks
}

export function sortProductsByChipScore(products, useCounts = {}) {
  return (products || []).slice().sort((a, b) => {
    const sa = chipScore(a, useCounts)
    const sb = chipScore(b, useCounts)
    if (sb !== sa) return sb - sa
    const ta = Number(a && a.total) || 0
    const tb = Number(b && b.total) || 0
    if (tb !== ta) return tb - ta
    return String((a && a.type_code) || '').localeCompare(String((b && b.type_code) || ''))
  })
}

export function filterChipProducts(products) {
  return (products || []).filter(
    (p) => p && (p.total > 0 || p.available > 0 || p.leased > 0 || p.occupied > 0),
  )
}

export function toChipItem(p) {
  const available = Number(p.available) || 0
  const leased = Number(p.leased) || 0
  const total = Number(p.total) || 0
  const occupied = Number(p.occupied) || 0
  // 1.2.17：chip 上显示「可用/总数」，在租与占用只在有值时追加，避免「9/0」这种看不懂的尾巴
  const extra = leased > 0 || occupied > 0 ? ` ·租${leased}/占${occupied}` : ''
  return {
    type: p.type_code,
    label: `${p.type_code} ${available}/${total}${extra}`,
    tooltip: `${p.type_code}｜总数 ${total} · 可用 ${available} · 在租 ${leased} · 占用 ${occupied}`,
    total,
    available,
    leased,
    occupied,
  }
}

export function loadChipUse(storage) {
  const store = storage || (typeof globalThis !== 'undefined' ? globalThis.localStorage : null)
  try {
    const raw = store && store.getItem ? store.getItem(CHIP_USE_KEY) : null
    const obj = raw ? JSON.parse(raw) : {}
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return {}
    return obj
  } catch (e) {
    return {}
  }
}

/** 点击某 type_code 后 +1，写回 localStorage，返回新计数表 */
export function bumpChipUse(typeCode, storage) {
  const store = storage || (typeof globalThis !== 'undefined' ? globalThis.localStorage : null)
  const key = String(typeCode || '').trim()
  const counts = { ...loadChipUse(store) }
  if (!key) return counts
  counts[key] = (Number(counts[key]) || 0) + 1
  try {
    if (store && store.setItem) store.setItem(CHIP_USE_KEY, JSON.stringify(counts))
  } catch (e) { /* quota / private mode */ }
  return counts
}

/**
 * 折叠：首项固定「全部」(type=null)，其余按分数取前 visibleMax-1；
 * 若当前选中项在折叠区则临时上提到可见区（挤出末位非选中项）。
 *
 * @returns {{ allChip: object, visible: object[], overflow: object[] }}
 */
export function foldProductChips(products, selectedType, useCounts = {}, visibleMax = CHIP_VISIBLE_MAX) {
  const ranked = sortProductsByChipScore(filterChipProducts(products), useCounts).map(toChipItem)
  const allChip = { type: null, label: '全部', isAll: true }
  const typeSlots = Math.max(0, Number(visibleMax) || CHIP_VISIBLE_MAX) - 1
  let visibleTypes = ranked.slice(0, Math.max(0, typeSlots))
  let overflow = ranked.slice(Math.max(0, typeSlots))

  const sel = selectedType == null || selectedType === '' ? null : String(selectedType)
  // 概况 / 全部设备伪键不参与上提
  if (sel && sel !== '__all__' && sel !== '__unclassified__') {
    const inVisible = visibleTypes.some((c) => c.type === sel)
    const oi = overflow.findIndex((c) => c.type === sel)
    if (!inVisible && oi >= 0) {
      const [promoted] = overflow.splice(oi, 1)
      if (typeSlots > 0 && visibleTypes.length >= typeSlots) {
        const dropped = visibleTypes.pop()
        if (dropped) overflow.unshift(dropped)
      }
      visibleTypes.push(promoted)
    }
  }

  return {
    allChip,
    visible: [allChip, ...visibleTypes],
    overflow,
  }
}
