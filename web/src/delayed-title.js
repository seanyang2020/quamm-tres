// 原生 title 悬浮提示延迟：鼠标持续停留满 1000ms 才显示，提前移开不显示。
// 不改变模板结构；悬浮时暂存并移除 title，离开时恢复，避免浏览器原生提示抢先弹出。
const DELAY_MS = 1000

function createTip() {
  const el = document.createElement('div')
  el.className = 'delayed-native-tip'
  el.setAttribute('role', 'tooltip')
  el.style.cssText = [
    'display:none', 'position:fixed', 'z-index:3000', 'max-width:360px',
    'padding:6px 10px', 'border-radius:4px', 'background:#303133', 'color:#fff',
    'font-size:12px', 'line-height:1.4', 'box-shadow:0 0 12px rgba(0,0,0,.12)',
    'pointer-events:none', 'white-space:pre-wrap', 'word-break:break-word',
  ].join(';')
  document.body.appendChild(el)
  return el
}

export function installDelayedNativeTitle() {
  if (typeof document === 'undefined' || window.__tresDelayedTitleInstalled) return
  window.__tresDelayedTitleInstalled = true
  let timer = null
  let activeEl = null
  let tipEl = null

  const ensureTip = () => {
    if (!tipEl) tipEl = createTip()
    return tipEl
  }

  const restoreTitle = (el) => {
    if (!el || !el.dataset || !el.dataset.delayedNativeTitle) return
    if (el.isConnected) el.setAttribute('title', el.dataset.delayedNativeTitle)
    delete el.dataset.delayedNativeTitle
  }

  const hide = ({ restore = true } = {}) => {
    if (timer) { clearTimeout(timer); timer = null }
    if (activeEl) {
      if (restore) restoreTitle(activeEl)
      activeEl = null
    }
    if (tipEl) tipEl.style.display = 'none'
  }

  const position = (el, tip) => {
    const rect = el.getBoundingClientRect()
    const gap = 8
    tip.style.display = 'block'
    const maxLeft = Math.max(8, window.innerWidth - tip.offsetWidth - 8)
    const left = Math.min(Math.max(8, rect.left + rect.width / 2 - tip.offsetWidth / 2), maxLeft)
    const above = rect.top - tip.offsetHeight - gap
    const top = above >= 8 ? above : Math.min(rect.bottom + gap, window.innerHeight - tip.offsetHeight - 8)
    tip.style.left = Math.round(left) + 'px'
    tip.style.top = Math.round(top) + 'px'
  }

  document.addEventListener('mouseover', (event) => {
    const source = event.target
    if (!(source instanceof Element)) return
    const target = source.closest('[title]')
    if (!target || target === activeEl) return
    if (activeEl) hide()
    const text = target.getAttribute('title')
    if (!text || !text.trim()) return
    activeEl = target
    target.dataset.delayedNativeTitle = text
    target.removeAttribute('title')
    if (timer) clearTimeout(timer)
    timer = setTimeout(() => {
      timer = null
      if (!activeEl || !activeEl.isConnected) { activeEl = null; return }
      const tip = ensureTip()
      tip.textContent = text
      position(activeEl, tip)
    }, DELAY_MS)
  }, true)

  document.addEventListener('mouseout', (event) => {
    if (!activeEl) return
    const to = event.relatedTarget
    if (to instanceof Node && activeEl.contains(to)) return
    hide()
  }, true)

  const dismiss = () => hide()
  window.addEventListener('scroll', dismiss, true)
  window.addEventListener('resize', dismiss)
  window.addEventListener('blur', dismiss)
  document.addEventListener('mousedown', dismiss, true)
}
