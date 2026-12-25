/**
 * TRES 控制台 hash 路由：解析 / 构建 / 历史写入决策。
 *
 * 规范形态：
 *   #/devices
 *   #/devices/type/<urlencoded-type>[?status=...]
 *   #/scheduling[?tab=queue|anomaly]
 *   #/onboarding  #/credentials  #/settings
 *   #/ctrlres[?card=powerres|settings][&node_id=...]
 *   #/device/<urlencoded-id>
 *
 * 兼容：#/wirelog #/powerres #/dashboard #/ # 以及 board/看板、
 *       #/ctrlres?tab=settings、#/ctrlres?card=comres&tab=settings。
 */

export const LEGACY_BOARD_KEYS = new Set(['dashboard', 'board', '看板'])
export const TOP_PAGES = ['devices', 'scheduling', 'onboarding', 'credentials', 'ctrlres', 'settings']
export const CTRLRES_CARDS = ['comres', 'powerres', 'settings']
export const DEVICE_STATUSES = ['all', 'online', 'offline', 'pending', 'occupied', 'available']
export const SCHEDULING_TABS = ['leases', 'queue', 'anomaly']

const TOP_PAGE_SET = new Set(TOP_PAGES)
const CTRLRES_CARD_SET = new Set(CTRLRES_CARDS)
const DEVICE_STATUS_SET = new Set(DEVICE_STATUSES)
const SCHEDULING_TAB_SET = new Set(SCHEDULING_TABS)

function decodePart(raw) {
  const s = String(raw || '')
  try { return decodeURIComponent(s) } catch { return s }
}

function splitHash(hashRaw) {
  let raw = String(hashRaw == null ? '' : hashRaw)
  if (raw.startsWith('#')) raw = raw.slice(1)
  const qIdx = raw.indexOf('?')
  let pathPart = qIdx >= 0 ? raw.slice(0, qIdx) : raw
  const query = qIdx >= 0 ? raw.slice(qIdx + 1) : ''
  pathPart = pathPart.replace(/^\/+/, '')
  return { pathPart, query, qs: new URLSearchParams(query) }
}

function extraQueryFrom(qs, skip) {
  const extra = {}
  if (!qs) return extra
  for (const [k, v] of qs.entries()) {
    if (skip.has(k)) continue
    extra[k] = v
  }
  return extra
}

function pathnameKey(pathname) {
  return String(pathname || '').replace(/^\//, '').split('/')[0] || ''
}

function emptyRoute(over = {}) {
  return {
    matched: true,
    passthrough: false,
    replace: false,
    unknown: false,
    page: 'devices',
    deviceId: '',
    deviceType: null,
    status: 'all',
    ctrlresCard: 'comres',
    schedulingTab: 'leases',
    extraQuery: {},
    canonical: '#/devices',
    ...over,
  }
}

function withCanonical(route, currentHash) {
  const canonical = buildTresHash(route)
  const cur = String(currentHash == null ? '' : currentHash)
  return {
    ...route,
    canonical,
    replace: !!(route.replace || cur !== canonical),
  }
}

export function buildTresHash(route) {
  if (!route) return '#/devices'
  if (route.passthrough) return String(route.canonical || '')
  const page = route.page || 'devices'
  if (page === 'device') {
    const id = String(route.deviceId || '').trim()
    return id ? ('#/device/' + encodeURIComponent(id)) : '#/devices'
  }
  if (page === 'devices') {
    const type = route.deviceType == null ? '' : String(route.deviceType).trim()
    if (!type) return '#/devices'
    let hash = '#/devices/type/' + encodeURIComponent(type)
    const status = String(route.status || 'all').toLowerCase()
    if (status && status !== 'all' && DEVICE_STATUS_SET.has(status)) {
      hash += '?status=' + encodeURIComponent(status)
    }
    return hash
  }
  if (page === 'ctrlres') {
    const qs = new URLSearchParams()
    const card = CTRLRES_CARD_SET.has(route.ctrlresCard) ? route.ctrlresCard : 'comres'
    if (card !== 'comres') qs.set('card', card)
    const extra = route.extraQuery && typeof route.extraQuery === 'object' ? route.extraQuery : {}
    for (const key of Object.keys(extra)) {
      if (key === 'card' || key === 'tab') continue
      const val = extra[key]
      if (val == null || val === '') continue
      qs.set(key, String(val))
    }
    const s = qs.toString()
    return '#/ctrlres' + (s ? ('?' + s) : '')
  }
  if (page === 'scheduling') {
    const tab = String(route.schedulingTab || 'leases').toLowerCase()
    if (tab && tab !== 'leases' && SCHEDULING_TAB_SET.has(tab)) {
      return '#/scheduling?tab=' + encodeURIComponent(tab)
    }
    return '#/scheduling'
  }
  if (TOP_PAGE_SET.has(page)) return '#/' + page
  return '#/devices'
}

function parseCtrlresCard(pathLower, qs) {
  if (pathLower === 'powerres') return 'powerres'
  if (pathLower === 'wirelog') return 'comres'
  const qc = String(qs.get('card') || '').toLowerCase()
  const qt = String(qs.get('tab') || '').toLowerCase()
  if (qc === 'powerres') return 'powerres'
  if (qc === 'settings' || qt === 'settings') return 'settings'
  if (CTRLRES_CARD_SET.has(qc)) return qc
  return 'comres'
}

function isScanHash(hashRaw, pathPart, qs) {
  const raw = String(hashRaw || '').replace(/^#/, '')
  if (/^scan=/i.test(raw)) return true
  if (String(pathPart || '').toLowerCase().startsWith('scan=')) return true
  return !!(qs && qs.get('scan'))
}

/**
 * @param {string} hashRaw location.hash
 * @param {string} [pathname] location.pathname，空 hash 时兼容旧路径段
 */
export function parseTresRoute(hashRaw, pathname = '') {
  const currentHash = String(hashRaw == null ? '' : hashRaw)
  const { pathPart, qs } = splitHash(currentHash)
  const pathLower = pathPart.toLowerCase()
  const segs = pathPart.split('/').filter(Boolean)
  const segsLower = segs.map((s) => s.toLowerCase())

  if (isScanHash(currentHash, pathPart, qs)) {
    return emptyRoute({
      passthrough: true,
      replace: false,
      canonical: currentHash || '#',
      page: 'devices',
    })
  }

  // #/device/{id}，保留原始大小写
  if (segsLower[0] === 'device' && segs.length >= 2) {
    const id = decodePart(segs.slice(1).join('/')).trim()
    if (id) {
      return withCanonical(emptyRoute({
        page: 'device',
        deviceId: id,
      }), currentHash)
    }
  }

  // #/devices 与 #/devices/type/<type>
  if (segsLower[0] === 'devices') {
    if (segsLower[1] === 'type' && segs.length >= 3) {
      const type = decodePart(segs.slice(2).join('/')).trim()
      let status = String(qs.get('status') || 'all').toLowerCase()
      if (!DEVICE_STATUS_SET.has(status)) status = 'all'
      if (type) {
        return withCanonical(emptyRoute({
          page: 'devices',
          deviceType: type,
          status,
        }), currentHash)
      }
    }
    return withCanonical(emptyRoute({ page: 'devices' }), currentHash)
  }

  // CtrlRes 及旧入口
  if (pathLower === 'ctrlres' || pathLower === 'wirelog' || pathLower === 'powerres'
    || segsLower[0] === 'ctrlres') {
    const card = parseCtrlresCard(pathLower, qs)
    const extraQuery = extraQueryFrom(qs, new Set(['card', 'tab']))
    const alias = pathLower === 'wirelog' || pathLower === 'powerres'
      || String(qs.get('tab') || '').toLowerCase() === 'settings'
      || String(qs.get('card') || '').toLowerCase() === 'comres'
    return withCanonical(emptyRoute({
      page: 'ctrlres',
      ctrlresCard: card,
      extraQuery,
      replace: alias,
    }), currentHash)
  }

  if (pathLower === 'scheduling' || segsLower[0] === 'scheduling') {
    let tab = String(qs.get('tab') || 'leases').toLowerCase()
    if (!SCHEDULING_TAB_SET.has(tab)) tab = 'leases'
    return withCanonical(emptyRoute({
      page: 'scheduling',
      schedulingTab: tab,
    }), currentHash)
  }

  if (TOP_PAGE_SET.has(pathLower) && pathLower !== 'devices' && pathLower !== 'ctrlres') {
    return withCanonical(emptyRoute({ page: pathLower }), currentHash)
  }

  const pathKey = pathnameKey(pathname).toLowerCase()
  const emptyHash = !currentHash || currentHash === '#' || currentHash === '#/' || !pathPart

  if (LEGACY_BOARD_KEYS.has(pathLower) || (emptyHash && LEGACY_BOARD_KEYS.has(pathKey))) {
    return withCanonical(emptyRoute({ page: 'devices', replace: true }), currentHash)
  }

  if (emptyHash) {
    if (pathKey === 'wirelog' || pathKey === 'powerres' || pathKey === 'ctrlres') {
      const card = pathKey === 'powerres' ? 'powerres' : 'comres'
      return withCanonical(emptyRoute({
        page: 'ctrlres',
        ctrlresCard: card,
        replace: true,
      }), currentHash)
    }
    if (TOP_PAGE_SET.has(pathKey) && pathKey !== 'devices') {
      return withCanonical(emptyRoute({ page: pathKey, replace: true }), currentHash)
    }
    return withCanonical(emptyRoute({ page: 'devices', replace: true }), currentHash)
  }

  return withCanonical(emptyRoute({
    matched: false,
    unknown: true,
    page: 'devices',
    replace: true,
  }), currentHash)
}

export function hashesEquivalent(a, b) {
  const ra = parseTresRoute(a)
  const rb = parseTresRoute(b)
  if (ra.passthrough || rb.passthrough) return String(a || '') === String(b || '')
  return buildTresHash(ra) === buildTresHash(rb)
}

/**
 * 决定是否写入历史：同一规范路由不重复 push；别名/空 hash 归一化用 replace。
 * @returns {{ mode: 'none'|'push'|'replace', hash: string }}
 */
export function planHistoryWrite(currentHash, nextRoute, opts = {}) {
  const nextHash = buildTresHash(nextRoute)
  const cur = String(currentHash == null ? '' : currentHash)
  const equivalent = hashesEquivalent(cur, nextHash)
  if (equivalent) {
    if (cur !== nextHash) return { mode: 'replace', hash: nextHash }
    return { mode: 'none', hash: nextHash }
  }
  if (opts.replace) return { mode: 'replace', hash: nextHash }
  return { mode: 'push', hash: nextHash }
}

export function routeFromPageKey(key, extras = {}) {
  let page = String(key || 'devices')
  let ctrlresCard = extras.ctrlresCard || 'comres'
  if (LEGACY_BOARD_KEYS.has(page) || page === 'dashboard') page = 'devices'
  if (page === 'wirelog') { page = 'ctrlres'; ctrlresCard = 'comres' }
  if (page === 'powerres') { page = 'ctrlres'; ctrlresCard = 'powerres' }
  if (page === 'device') {
    return emptyRoute({ page: 'device', deviceId: extras.deviceId || '' })
  }
  if (page === 'ctrlres') {
    return emptyRoute({
      page: 'ctrlres',
      ctrlresCard: CTRLRES_CARD_SET.has(ctrlresCard) ? ctrlresCard : 'comres',
      extraQuery: extras.extraQuery || {},
    })
  }
  if (page === 'devices') {
    return emptyRoute({
      page: 'devices',
      deviceType: extras.deviceType == null ? null : extras.deviceType,
      status: extras.status || 'all',
    })
  }
  if (page === 'scheduling') {
    return emptyRoute({
      page: 'scheduling',
      schedulingTab: extras.schedulingTab || 'leases',
    })
  }
  if (TOP_PAGE_SET.has(page)) return emptyRoute({ page })
  return emptyRoute({ page: 'devices', unknown: true, matched: false, replace: true })
}
