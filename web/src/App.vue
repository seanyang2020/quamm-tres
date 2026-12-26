<script setup>
import { capStatusTagType, capStatusLabel } from './capStatus.js'
import NodeDiagnostics from './NodeDiagnostics.vue'
import NodeUpdateCheck from './NodeUpdateCheck.vue'
import EntityId from './EntityId.vue'
import EntityName from './EntityName.vue'
import DeviceLeaseHistory from './DeviceLeaseHistory.vue'
import { virtualSerialTargets, serialPoolCounts } from './virtualSerial.mjs'
import DebugResources from './DebugResources.vue'
import ComputerLogin from './ComputerLogin.vue'
import PhoneAssist from './PhoneAssist.vue'
import { phoneBrowser } from './loginAssist.js'
function deviceReasonText(reason) {
  return ({ no_binding: "未绑定串口", node_offline: "串口节点离线", link_unknown: "链路尚未验证", endpoint_unreachable: "端点不可达", probe_no_response: "探测无响应", probe_failed: "探测失败" })[reason] || reason
}

import { nextTick, ref, reactive, computed, watch, onMounted, onUnmounted, h } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  SLOT_MAX as PR_SLOT_MAX,
  MAX_POWER_CHANNELS as PR_MAX_POWER_CHANNELS,
  collectModelClasses,
  countEnabledPowerBindings,
  filterBindTargets,
  powerChannelBindBlocked,
  powerChannelBindBlockReason,
} from './powerresBindTargets.js'
import {
  virtualPowerTargets,
  aggregateDevices as prAggregateDevices,
  filterDeviceOverview as prFilterDeviceOverview,
} from './powerresDevices.js'
import { appUrl } from './appBase.js'
import {
  buildWlShellUrl,
  elementWlShellConfirm,
  hubShellFallbackUrl as buildHubShellFallbackUrl,
  openWlShellPage,
} from './wlShell.mjs'
import {
  CHIP_VISIBLE_MAX,
  foldProductChips,
  loadChipUse,
  bumpChipUse,
} from './productChips.js'
import {
  forceBindBody, replacementState,
  associationAction,
  associationActionLabel,
  associationBindBody,
  associationBlockedReason,
  associationConfirmText,
  associationConfirmTitle,
  associationMatchText,
  associationOwnerText,
  canAssociatePort,
  associationFilters, updateAssociationFilters, associationNodes, filterAssociationOptions,
  isDeviceLeased,
  sortAssociationOptions,
} from './wirelogAssociation.js'
import { debugLeaseActionLabel, debugLeaseConfirmText } from './debug-resources.mjs'
import {
  parseTresRoute,
  buildTresHash,
  planHistoryWrite,
  routeFromPageKey,
  hashesEquivalent,
} from './tresRoute.mjs'

const pages = [
  { key: 'devices', label: '设备中心' },
  { key: 'scheduling', label: '资源调度' },
  { key: 'onboarding', label: '接入申请', admin: true, tokenOnly: true },
  { key: 'credentials', label: '凭据', tokenOnly: true },
  { key: 'ctrlres', label: 'CtrlRes' },
  { key: 'settings', label: '设置' },
]
const active = ref('devices')
const LEGACY_BOARD_KEYS = new Set(['dashboard', 'board', '看板'])
/** PT3b：设备独立详情页 #/device/{id} */
const devicePageId = ref('')
const devicePage = ref(null)          // GET /api/devices/{id}
const devicePageLoading = ref(false)
const devicePageError = ref('')       // 404 / 网络等
const deviceCaps = ref({ enabled: true, items: [], revision: 0 })
const deviceCapsLoading = ref(false)
const deviceSerial = ref(null)        // GET /api/devices/{id}/serial
const deviceSerialLoading = ref(false)
const devicePowerBindings = ref([])   // 本设备电源绑定行
const devicePowerLoading = ref(false)
const devicePowerAlert = ref('')      // 解绑成功等提示
const devicePowerNoteDlg = reactive({
  visible: false,
  saving: false,
  id: null,
  node_id: '',
  power_dev: '',
  channel: null,
  note: '',
})
/** PT4a：详情页节点归属 / 可绑定通道 */
const devicePowerNodeId = ref('')           // 推断或手选的 node_id
const devicePowerNodeSource = ref('')       // serial | binding | manual | ''
const devicePowerNodePicking = ref(false)   // 显示节点下拉（强制选 / 重新选择）
const devicePowerInventory = ref([])        // 当前节点 inventory
const devicePowerInvLoading = ref(false)
const devicePowerBindBusy = ref('')         // 绑定中行键 power_dev::channel
const devicePowerCandOpen = ref(['candidates']) // 可绑定区块默认展开
const devicePowerConfigOpen = ref([]) // 电源配置默认折叠（仅 admin）
const deviceActionBusy = reactive({}) // actionKey|bindingKey → bool
const deviceActionFail = reactive({}) // key → { phase, code, message }
const deviceHoldMs = ref(3000)
/** PT10a：ADB 卡内调试区（切设备清空） */
const adbPanelOpen = ref(false)
const adbCmd = ref('')
const adbOut = ref(null) // { result, rc, stdout, stderr, duration_ms, truncated, stripped, stdout_raw? }
const adbBusy = ref(false)
const adbErr = ref('')
const adbKeepAnsi = ref(false)
const adbHistory = ref([])
const adbHistIdx = ref(-1)
const ADB_HIST_KEY = 'tres.adb.cmd.history'
const ADB_QUICK_CMDS = [
  { label: 'id', cmd: 'id' },
  { label: 'model', cmd: 'getprop ro.product.model' },
  { label: 'battery', cmd: 'dumpsys battery' },
]
function loadAdbHistory() {
  try {
    const raw = localStorage.getItem(ADB_HIST_KEY)
    const arr = raw ? JSON.parse(raw) : []
    adbHistory.value = Array.isArray(arr) ? arr.map(String).filter(Boolean).slice(0, 50) : []
  } catch (e) {
    adbHistory.value = []
  }
}
function pushAdbHistory(cmd) {
  const c = String(cmd || '').trim()
  if (!c) return
  const next = [c, ...adbHistory.value.filter((x) => x !== c)].slice(0, 50)
  adbHistory.value = next
  adbHistIdx.value = -1
  try { localStorage.setItem(ADB_HIST_KEY, JSON.stringify(next)) } catch (e) { /* ignore */ }
}
loadAdbHistory()
/** PT6a：设备中心列表「电源」popover 缓存（按设备只拉一次 capabilities） */
const listPowerCapsCache = reactive({})   // device_id → { items, loading, error, loaded }
const listPowerHoldMs = ref(3000)
const settingsTab = ref('system')
const schedulingTab = ref('leases')
/** CtrlRes 卡片：comres | powerres | settings；默认 COMRes */
const ctrlresCard = ref('comres')
/** COMRes 子页签：nodes | pool；默认节点视图（设置已上提为 CtrlRes 顶级页签） */
const comresTab = ref('nodes')
// 0.54.30 起默认隐藏「设备资源包」子页签；接口 /api/comres/bundles 与页面代码
// 均保留，把开关改回 true 即可恢复。
const SHOW_COMRES_BUNDLES = false
const COMRES_TABS = [
  { key: 'nodes', label: '节点视图' },
  { key: 'pool', label: '资源池视图' },
  ...(SHOW_COMRES_BUNDLES ? [{ key: 'bundles', label: '设备资源包' }] : []),
]

// ---- 认证状态 ----
const booting = ref(true)
const me = ref(null)                 // {email, name, role} | null
const needsSetup = ref(false)
const phone = phoneBrowser(navigator.userAgent)
const assistLink = ref(phone && new URLSearchParams(location.search).get('assist') === '1')
const inWechat = /MicroMessenger/i.test(navigator.userAgent)
const phoneMenu = ref(false)
const rememberPhone = ref(false)
const qrLogin = ref(false)
const loginToken = ref('')
const loginError = ref('')
const setupEmail = ref('')
const setupName = ref('')
const setupResult = ref(null)
const setupError = ref('')

// ---- 数据 ----
const dashboard = ref(null)
const devices = ref([])
// v0.17：设备按机型分组 + 关键字搜索 / 机型筛选
const deviceSearch = ref('')
const detailOsKindFilter = ref('all')  // 1.2.10：固件类型筛选
const detailFwFamilyFilter = ref('all')  // 1.2.11：品类二级筛选
const ALL_DEVICES = '__all__'       // 概况「全部设备」明细的特殊标识，不是真实机型
const UNCLASSIFIED = '__unclassified__'  // model_class 为空的非 retired 设备伪分组
const UNCLASSIFIED_LABEL = '待确认设备'
const selectedDeviceType = ref(null) // null=概况、'__all__'=全部设备、其它=具体机型

function modelClassKey(d) {
  const mc = (d && d.model_class != null) ? String(d.model_class).trim() : ''
  return mc || UNCLASSIFIED
}
function modelClassLabel(key) {
  return key === UNCLASSIFIED ? UNCLASSIFIED_LABEL : key
}
const detailStatusTab = ref('all')
const detailPage = ref(1)
const detailPageSize = ref(25)
const deviceProbeSort = ref('') // '' | ascending | descending
/** 顶部统计卡筛选：null=未筛；all/online/offline/pending/occupied/available */
const statsFilter = ref(null)
// v0.23 截图预览 / v0.24 截图生命周期（元数据、重新截图、历史、存储管理）
const screenshotVisible = ref(false)
const screenshotUrl = ref('')
const screenshotMeta = ref(null)
const screenshotBusy = ref('')
const screenshotRotate = ref(0)            // 重新截图所选旋转 0/90/180/270
const screenshotDeviceId = ref('')         // 当前预览/重新截图对应的设备
const retaking = ref(false)
const screenshotHistoryVisible = ref(false)
const screenshotHistoryDevice = ref('')
const screenshotHistory = ref([])
const screenshotHistoryLoading = ref(false)
const screenshotStats = ref(null)
const screenshotStatsLoading = ref(false)
const rotateOptions = [0, 90, 180, 270]
const classifiedDevices = computed(() => devices.value.filter((d) => d && d.status !== 'retired'))
const deviceTotals = computed(() => {
  const list = classifiedDevices.value
  const occupied = list.filter((d) => d.status === 'occupied').length
  const available = list.filter((d) => d.status === 'available').length
  const offline = list.filter((d) => d.status === 'offline').length
  const pending = list.filter((d) => d.status === 'pending').length
  return {
    total: list.length,
    occupied,
    available,
    offline,
    pending,
    online: available + occupied,
  }
})
// 机型余量 chips：频度排序 + 首行最多 CHIP_VISIBLE_MAX（含「全部」），其余进下拉（1.2.8）
const chipUseCounts = ref(loadChipUse())
const productChipFold = computed(() => {
  const products = (dashboard.value && dashboard.value.products) || []
  return foldProductChips(products, selectedDeviceType.value, chipUseCounts.value, CHIP_VISIBLE_MAX)
})
/** 有机型数据才渲染整块（含「全部」行） */
const productChips = computed(() => {
  const products = (dashboard.value && dashboard.value.products) || []
  return products.filter((p) => p && (p.total > 0 || p.available > 0 || p.leased > 0 || p.occupied > 0))
})
const visibleProductChips = computed(() => productChipFold.value.visible)
const overflowProductChips = computed(() => productChipFold.value.overflow)
const patrolBusy = ref(false)
const deviceOverview = computed(() => {
  const map = new Map()
  for (const d of classifiedDevices.value) {
    const key = modelClassKey(d)
    if (!map.has(key)) map.set(key, [])
    map.get(key).push(d)
  }
  return [...map.entries()].map(([type, list]) => ({
    type,
    label: modelClassLabel(type),
    count: list.length,
    available: list.filter((d) => d.status === 'available').length,
    occupied: list.filter((d) => d.status === 'occupied').length,
    offline: list.filter((d) => d.status === 'offline').length,
    pending: list.filter((d) => d.status === 'pending').length,
  })).sort((a, b) => {
    if (a.type === UNCLASSIFIED) return 1
    if (b.type === UNCLASSIFIED) return -1
    return a.type.localeCompare(b.type)
  })
})
// 当前明细的原始集合（不含状态与搜索过滤），用于 tab 计数
const detailBaseDevices = computed(() => {
  if (selectedDeviceType.value === ALL_DEVICES) return classifiedDevices.value
  return classifiedDevices.value.filter((d) => modelClassKey(d) === selectedDeviceType.value)
})
// 状态 tab 计数基于原始集合，与搜索无关
const detailCounts = computed(() => {
  const list = detailBaseDevices.value
  return {
    all: list.length,
    occupied: list.filter((d) => d.status === 'occupied').length,
    available: list.filter((d) => d.status === 'available').length,
    offline: list.filter((d) => d.status === 'offline').length,
    pending: list.filter((d) => d.status === 'pending').length,
  }
})
// 状态 + 搜索过滤后的完整列表（分页前）；支持按最近探测排序
const detailFilteredDevices = computed(() => {
  let list = detailBaseDevices.value
  if (detailStatusTab.value !== 'all') {
    list = list.filter((d) => d.status === detailStatusTab.value)
  } else if (statsFilter.value === 'online') {
    list = list.filter((d) => d.status === 'available' || d.status === 'occupied')
  }
  if (detailOsKindFilter.value && detailOsKindFilter.value !== 'all') {
    const want = detailOsKindFilter.value
    list = list.filter((d) => {
      const k = (d.os_kind || 'unknown').trim() || 'unknown'
      return k === want
    })
  }
  if (detailFwFamilyFilter.value && detailFwFamilyFilter.value !== 'all') {
    const want = detailFwFamilyFilter.value
    list = list.filter((d) => (d.fw_family_key || '') === want)
  }
  const kw = deviceSearch.value.trim().toLowerCase()
  if (kw) {
    list = list.filter((d) =>
      [d.device_id, d.display_name, d.project_name, d.position_code, d.owner, d.adb_address,
       d.status, d.health_level, d.mac, d.register_agent, d.os_kind, d.os_version, d.firmware_version,
       d.fw_family_label, d.product_device]
        .filter((v) => v !== null && v !== undefined).join(' ').toLowerCase().includes(kw))
  }
  const order = deviceProbeSort.value
  if (order === 'ascending' || order === 'descending') {
    const mul = order === 'ascending' ? 1 : -1
    list = list.slice().sort((a, b) => {
      const ta = parseUtcDate(deviceProbeAt(a))
      const tb = parseUtcDate(deviceProbeAt(b))
      const va = ta ? ta.getTime() : 0
      const vb = tb ? tb.getTime() : 0
      if (va === vb) return 0
      return va < vb ? -mul : mul
    })
  }
  return list
})
function onDeviceSortChange({ prop, order }) {
  deviceProbeSort.value = (prop === 'last_probe_at' && order) ? order : ''
}
// 当前页数据
const detailDevices = computed(() => {
  const start = (detailPage.value - 1) * detailPageSize.value
  return detailFilteredDevices.value.slice(start, start + detailPageSize.value)
})
const detailTitle = computed(() => {
  if (selectedDeviceType.value === ALL_DEVICES) return '全部设备'
  if (selectedDeviceType.value === UNCLASSIFIED) return UNCLASSIFIED_LABEL
  return selectedDeviceType.value
})
// 品类详情页点「添加设备」时预填该品类（全部设备 / 未分类页不预填）
const prefillType = computed(() => {
  const t = selectedDeviceType.value
  if (!t || t === ALL_DEVICES || t === UNCLASSIFIED) return ''
  return t
})
const detailRangeStart = computed(() => detailFilteredDevices.value.length === 0 ? 0 : (detailPage.value - 1) * detailPageSize.value + 1)
const detailRangeEnd = computed(() => Math.min(detailPage.value * detailPageSize.value, detailFilteredDevices.value.length))

// 切换品类 / 状态 / 搜索 / 固件类型时回到第 1 页
watch([selectedDeviceType, detailStatusTab, deviceSearch, detailOsKindFilter, detailFwFamilyFilter], () => { detailPage.value = 1 })
watch(detailOsKindFilter, () => { detailFwFamilyFilter.value = 'all' })
// 每页条数变化时保留筛选，仅把页码收敛到有效范围
watch([detailPageSize, () => detailFilteredDevices.value.length], () => {
  const maxPage = Math.max(1, Math.ceil(detailFilteredDevices.value.length / detailPageSize.value))
  if (detailPage.value > maxPage) detailPage.value = maxPage
})
const STATUS_LABEL = {
  occupied: '已分配', available: '空闲', offline: '离线', pending: '待检', online: '在线', all: '全部',
}
const emptyDetailText = computed(() => {
  const kw = deviceSearch.value.trim()
  const total = detailCounts.value.all
  if (kw) return `没有匹配「${kw}」的设备（${detailTitle.value} 共 ${total} 台）`
  if (statsFilter.value === 'online') {
    return `${detailTitle.value} · 在线 暂无设备（该机型共 ${total} 台）`
  }
  if (detailStatusTab.value !== 'all') {
    return `${detailTitle.value} · ${STATUS_LABEL[detailStatusTab.value] || detailStatusTab.value} 暂无设备（该机型共 ${total} 台）`
  }
  return `${detailTitle.value} 暂无设备`
})
function currentDevicesStatus() {
  if (selectedDeviceType.value === ALL_DEVICES) {
    if (statsFilter.value === 'online') return 'online'
    if (detailStatusTab.value && detailStatusTab.value !== 'all') return detailStatusTab.value
    return 'all'
  }
  return detailStatusTab.value || 'all'
}
function showAllInDetail() {
  detailStatusTab.value = 'all'
  statsFilter.value = selectedDeviceType.value === ALL_DEVICES ? 'all' : null
  deviceSearch.value = ''
  detailOsKindFilter.value = 'all'
  detailFwFamilyFilter.value = 'all'
  detailPage.value = 1
  if (selectedDeviceType.value) {
    navigateAppRoute({
      page: 'devices',
      deviceType: selectedDeviceType.value,
      status: 'all',
    }, { replace: true, skipLoad: true })
  }
}

function osKindTagType(kind) {
  const k = (kind || 'unknown').trim() || 'unknown'
  if (k === 'linux_xos') return 'primary'
  if (k === 'android') return 'success'
  if (k === 'nuttx') return 'warning'
  if (k === 'rtthread') return 'info'
  if (k === 'linux') return ''
  return 'info'
}

function osKindLabel(kind) {
  const k = (kind || '').trim()
  if (k === 'linux_xos') return 'XOS'
  if (k === 'android') return 'Android'
  if (k === 'nuttx') return 'NuttX'
  if (k === 'rtthread') return 'RT'
  if (k === 'linux') return 'Linux(非XOS)'
  return '待识别'
}

function firmwareCellHasVersion(row) {
  return !!(row && (row.os_version || row.firmware_version || row.android_version || '').toString().trim())
}

function firmwareCellText(row) {
  if (row && row.firmware_display) return row.firmware_display
  const fam = (row && row.fw_family_label) || ''
  const kind = (row && row.os_kind) || ''
  const label = fam || osKindLabel(kind)
  const ver = (row.os_version || row.firmware_version || row.android_version || '').trim()
  if ((!kind || kind === 'unknown') && !fam && !ver) return `[${label}] 未采集`
  return ver ? `[${label}] ${ver}` : `[${label}] 未采集`
}

function firmwareCellGrey(row) {
  const kind = (row && row.os_kind) || ''
  return (!kind || kind === 'unknown') || !firmwareCellHasVersion(row)
}

/** 同 os_version（去时间戳前缀）跨 family → 黄标 */
const sharedVersionDeviceIds = computed(() => {
  const list = detailBaseDevices.value || []
  const byVer = new Map()
  const stripTs = (v) => {
    const s = String(v || '').trim()
    const m = s.match(/^(.+)_\d{8}_\d{6}$/)
    return m ? m[1] : s
  }
  for (const d of list) {
    const ver = (d.os_version || '').trim()
    if (!ver) continue
    const key = stripTs(ver)
    if (!byVer.has(key)) byVer.set(key, [])
    byVer.get(key).push(d)
  }
  const flagged = new Set()
  for (const rows of byVer.values()) {
    const fams = new Set(rows.map((d) => d.fw_family_key || '').filter(Boolean))
    if (fams.size > 1) {
      rows.forEach((d) => flagged.add(d.device_id))
    }
  }
  return flagged
})

const fwFamilyFilterOptions = computed(() => {
  let list = detailBaseDevices.value || []
  if (detailOsKindFilter.value && detailOsKindFilter.value !== 'all') {
    const want = detailOsKindFilter.value
    list = list.filter((d) => ((d.os_kind || 'unknown').trim() || 'unknown') === want)
  }
  const map = new Map()
  for (const d of list) {
    const key = d.fw_family_key
    if (!key) continue
    if (!map.has(key)) {
      map.set(key, { key, label: d.fw_family_label || key, count: 0 })
    }
    map.get(key).count += 1
  }
  return [...map.values()].sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))
})

function bindingVerdict(row) {
  const ev = (row && row.probe_evidence) || []
  const hit = ev.find((e) => e && e.rule === 'binding_verdict')
  if (!hit || !hit.snippet) return null
  try {
    return typeof hit.snippet === 'string' ? JSON.parse(hit.snippet) : hit.snippet
  } catch {
    return { verdict: hit.snippet }
  }
}

async function probeOsOne(row) {
  if (!row || !row.device_id) return
  const id = row.device_id
  probeOsBusy.value = id
  try {
    const r = await api(`/api/devices/${encodeURIComponent(id)}/probe-os`, { method: 'POST' })
    const fam = r.fw_family_label || (r.identity && r.identity.fw_family_label) || ''
    const ver = r.os_version || ''
    const tail = fam ? ` · [${fam}]${ver ? ' ' + ver : ''}` : ''
    ElMessage.success(`固件识别：${osKindLabel(r.os_kind)}（置信度 ${r.confidence ?? 0}）${tail}`)
    await loadDevices()
    if (devicePage.value && devicePage.value.device_id === id) {
      await refreshDevicePage()
    }
  } catch (e) {
    ElMessage.error(e.message || String(e))
  } finally {
    probeOsBusy.value = ''
  }
}

function openDeviceDetail(type, status = 'all') {
  selectedDeviceType.value = type
  detailStatusTab.value = (status === 'online') ? 'all' : status
  deviceSearch.value = ''
  detailOsKindFilter.value = 'all'
  detailFwFamilyFilter.value = 'all'
  detailPage.value = 1
  if (type === ALL_DEVICES) {
    statsFilter.value = status === 'all' ? 'all' : status
  } else {
    statsFilter.value = null
  }
  navigateAppRoute({
    page: 'devices',
    deviceType: type,
    status: status || 'all',
  }, { skipLoad: true })
}
function openDeviceType(type) { openDeviceDetail(type, 'all') }
/** 顶部统计卡：再点同一卡取消筛选，回到概况 */
function toggleStatsFilter(key) {
  if (statsFilter.value === key) {
    statsFilter.value = null
    selectedDeviceType.value = null
    detailStatusTab.value = 'all'
    deviceSearch.value = ''
    detailPage.value = 1
    navigateAppRoute({ page: 'devices', deviceType: null, status: 'all' }, { skipLoad: true })
    return
  }
  statsFilter.value = key
  selectedDeviceType.value = ALL_DEVICES
  deviceSearch.value = ''
  detailPage.value = 1
  detailStatusTab.value = (key === 'all' || key === 'online') ? 'all' : key
  navigateAppRoute({
    page: 'devices',
    deviceType: ALL_DEVICES,
    status: key || 'all',
  }, { skipLoad: true })
}
function openOverviewStat(status) { toggleStatsFilter(status) }
function onDetailStatusTabChange(name) {
  if (selectedDeviceType.value !== ALL_DEVICES) {
    statsFilter.value = null
  } else {
    statsFilter.value = name === 'all' ? 'all' : name
  }
  if (!selectedDeviceType.value) return
  const next = {
    page: 'devices',
    deviceType: selectedDeviceType.value,
    status: currentDevicesStatus(),
  }
  if (hashesEquivalent(window.location.hash, buildTresHash(next))) return
  navigateAppRoute(next, { replace: true, skipLoad: true })
}
function backToOverview() {
  selectedDeviceType.value = null
  statsFilter.value = null
  detailStatusTab.value = 'all'
  navigateAppRoute({ page: 'devices', deviceType: null, status: 'all' }, { skipLoad: true })
}

const leases = ref([])
const releasingDevices = ref([])
const credentials = ref([])
const credentialTab = ref('active')
const notices = ref([])
const patrolRuns = ref([])
const queueData = ref(null)
const anomalies = ref(null)
const audit = ref(null)
const auditAction = ref('')
const feedbackUrl = appUrl('?feedback=web', window.location.pathname)
const feedbackTypes = { bug: '问题', improvement: '建议', question: '疑问', praise: '鼓励' }
const feedbackDetail = ref(null)
const feedbackList = ref([])

async function viewFeedback(row) {
  try {
    const materials = row.has_evidence ? await api('/api/feedback/' + row.feedback_id + '/evidence') : {}
    feedbackDetail.value = { ...row, ...materials }
  } catch (e) {
    ElMessage.error(e.message)
  }
}
const feedbackStatus = ref('')
const settings = ref(null)
const settingsForm = ref({
  patrol_interval_minutes: 30,
  pending_patrol_interval_minutes: 10,
  probe_backend: 'real',
  patrol_fail_threshold: 2,
  holder_concurrency_limit: 2,
  allow_apply_when_suspect: false,
  lease_ttl_minutes: 30,
  lease_grace_minutes: 10,
  lease_max_minutes: 240,
  offer_window_seconds: 60,
  credential_valid_days: 90,
  heartbeat_required: true,
  heartbeat_interval_minutes: 75,
  heartbeat_miss_grace_minutes: 10,
  screenshot_max_per_device: 10,
  screenshot_retention_days: 14,
  screenshot_total_max: 500,
  screenshot_cleanup_on_release: true,
  pending_auto_recover_enabled: true,
  pending_knock_eventcode: '2223',
  pending_knock_timeout: 10,
  knock_projects: [],
})
const settingsSaving = ref(false)
const knockProjectOptions = ref([])

const contacts = ref([])
const contactForm = ref({ email: '', name: '', note: '' })
const editDialog = ref(false)
const editRow = ref({ email: '', name: '', note: '' })
const smtp = ref(null)
const smtpTestTo = ref('')
const sendForm = ref({ emails: [], manual_emails: '', manual_holders: [], role: 'user', note: '', valid_days: 90 })
const holderDraft = ref({ name: '', note: '' })
const previewVisible = ref(false)
const preview = ref(null)          // batch-generate 返回的完整响应
const generating = ref(false)
const sending = ref(false)
const sendResults = ref([])
// 同一批发放请求的幂等键：网络重试时保持不变，避免重复建凭据；发送完成或放弃后换新
const idempotencyKey = ref('')
function newIdempotencyKey() {
  idempotencyKey.value = (window.crypto && crypto.randomUUID)
    ? crypto.randomUUID()
    : 'idem-' + Date.now() + '-' + Math.random().toString(16).slice(2)
}
newIdempotencyKey()

// Web 手工添加设备（两步：探测 -> 确认注册）
const deviceAddVisible = ref(false)
const deviceAddStep = ref(1)
const deviceAddProbing = ref(false)
const deviceAddSaving = ref(false)
const deviceAddForm = ref({ ip: '', port: 5555, hint_model: '' })
const deviceAddProbe = ref(null)
const deviceAddConfirm = ref({ position_code: '', owner: '', model_class: '', display_name: '', note: '', share_scope: 'shared', allowed_emails: [], allowed_agent_labels: [] })
// v0.29.2 指定名单「允许 Agent」：按邮箱从有效凭据拉取可选项
const deviceAddAgentInfo = ref({})
const deviceAddAgentSeen = ref(new Set())
const deviceAddAgentAuto = ref(new Set())
// 设备发现模式
const deviceAddMode = ref('ip')
const discoveryNetworks = ref('')
const discovering = ref(false)
const discoveryResults = ref([])
// UART（串口）接入：从未绑定的串口资源直接建一台「串口为主通道」的设备
const serialAddResources = ref([])
const serialAddLoading = ref(false)
const serialAddPick = ref(null)
const serialProbingKey = ref('')

function openDeviceAdd(presetModel) {
  // v0.29.2：打开即刷新机型字典，避免刚派生/新增的机型在下拉里看不到
  // 品类详情页进入时带 presetModel，弹窗里直接预选该品类
  const preset = presetModel || ''
  loadProductTypes()
  deviceAddStep.value = 1
  deviceAddMode.value = 'ip'
  deviceAddProbe.value = null
  deviceAddForm.value = { ip: '', port: 5555, hint_model: preset }
  deviceAddConfirm.value = { position_code: '', owner: '', model_class: preset, display_name: '', note: '', share_scope: 'shared', allowed_emails: [], allowed_agent_labels: [] }
  deviceAddAgentInfo.value = {}
  deviceAddAgentSeen.value = new Set()
  deviceAddAgentAuto.value = new Set()
  discoveryNetworks.value = ''
  discoveryResults.value = []
  serialAddResources.value = []
  serialAddPick.value = null
  deviceAddVisible.value = true
}

async function loadSerialAddResources() {
  serialAddLoading.value = true
  try {
    const [r] = await Promise.all([api('/api/wirelog/serial-resources'), refreshVirtualBindings(true)])
    serialAddResources.value = (r.resources || [])
  } catch (e) { ElMessage.error('读取串口资源失败：' + String(e.message || e)) }
  finally { serialAddLoading.value = false }
}

function serialIdentity(row) {
  const p = row.probe || {}
  const ident = p.identity || {}
  return {
    mac: (ident.mac || row.shell_mac || '').toLowerCase(),
    sn: ident.sn || '',
    ip: ident.ip || row.shell_ip || '',
    model: (p.system || {}).project || (p.system || {}).model || '',
    verdict: p.verdict || '',
  }
}

function serialReady(row) {
  return row.node_status === 'online'
    && (!!row.shell_reachable || ['online', 'probed'].includes(String(row.health_state || '').toLowerCase()))
}

function serialQualified(row) {
  return serialLevel(row) === 'L3'
}

// 残留假指纹：verdict=partial，或 net 段所有网卡 DOWN / MAC 全 00:00:00:00:00:00
function serialFingerprintFake(row) {
  const p = row.probe || {}
  if (p.verdict === 'partial') return true
  const nics = Array.isArray(p.net) ? p.net.filter((n) => n && typeof n === 'object') : []
  if (!nics.length) return false
  const zero = ['', '00:00:00:00:00:00', 'ff:ff:ff:ff:ff:ff']
  const allDown = nics.every((n) => !n.up)
  const allZero = nics.every((n) => zero.includes(String(n.mac || '').trim().toLowerCase()))
  return allDown || allZero
}

function serialLevel(row) {
  const p = row.probe || {}
  const id = (p.identity || {})
  if (serialFingerprintFake(row)) return serialReady(row) ? 'L2' : 'L0'
  if (id.mac || id.sn || id.ip) return serialReady(row) ? 'L3' : 'L0'
  return serialReady(row) ? 'L2' : 'L0'
}

async function probeSerialResource(row) {
  const key = row.node_id + ':' + row.slot
  if (serialProbingKey.value) return
  serialProbingKey.value = key
  try {
    const r = await api('/api/wirelog/nodes/' + row.node_id + '/slots/' + row.slot
      + '/probe-serial', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
    if (r.level === 'L3') {
      ElMessage.success('探测成功 L3：MAC ' + (r.identity?.mac || '—')
        + ' / SN ' + (r.identity?.sn || '—') + ' / IP ' + (r.identity?.ip || '—'))
    } else if (r.level === 'L2') {
      ElMessage.warning('串口有响应，但没取到 MAC/SN/IP（L2）；不允许添加，请检查设备或补身份')
    } else {
      ElMessage.error('探测失败：没有收到串口响应（L0）')
    }
    await loadSerialAddResources()
  } catch (e) {
    ElMessage.error('手动探测失败：' + String(e.message || e))
  } finally { serialProbingKey.value = '' }
}

function onSerialRowClick(row) {
  if (serialTarget.value(row) || virtualUnknown.value) {
    ElMessage.info(serialTarget.value(row) || '虚拟绑定待核实，请刷新')
    return
  }
  if (row.bound_device_id) {
    ElMessage.info('该串口已绑定设备：' + serialBoundRemark(row))
    return
  }
  if (!serialQualified(row)) {
    ElMessage.info('该串口未达 L3，先点「探测」补齐指纹')
    return
  }
  pickSerialResource(row)
}

function serialBoundRemark(row) {
  const dev = row.bound_device || {}
  const name = dev.display_name || dev.device_id || row.bound_device_id
  return dev.status === 'retired'
    ? `绑定已失效（retired）：${name}，可解绑后重加`
    : `已绑定 ${name}/${dev.status || 'unknown'}`
}

async function unbindSerialSlot(row) {
  try {
    await ElMessageBox.confirm(
      `确定解绑 ${row.node_name || row.node_id} · ${row.com_name || row.tty_name || ('COM' + row.slot)}`
        + `（${serialBoundRemark(row)}）？`,
      '解绑确认', { type: 'warning' })
  } catch { return }
  try {
    await api(`/api/wirelog/nodes/${row.node_id}/slots/${row.slot}/detach`,
      { method: 'POST' })
    ElMessage.success('已解绑')
    await loadSerialAddResources()
  } catch (e) {
    ElMessage.error('解绑失败：' + String(e.message || e))
  }
}

function pickSerialResource(row) {
  if (row.bound_device_id) {
    ElMessage.warning('该串口已绑定设备，不能重复添加：' + serialBoundRemark(row))
    return
  }
  if (!serialQualified(row)) {
    ElMessage.warning('该串口未达 L3（需可达且取到 MAC/SN/IP），不能添加')
    return
  }
  const p = row.probe || {}
  if (p.verdict !== 'manual_probe') {
    ElMessage.warning('该指纹来自自动探测（非手动探测），请确认当前接的就是这台设备')
  }
  const id = serialIdentity(row)
  serialAddPick.value = row
  deviceAddProbe.value = {
    serial: true,
    probe: {
      level: 'L3',
      mac: id.mac, sn: id.sn, model: id.model,
      endpoint: row.endpoint, com: row.com_name || row.tty_name,
      node: row.node_name || row.node_id, slot: row.slot,
      reachable: true,
    },
    identity_match: { result: 'new' },
  }
  const model = enabledProductTypes.value.some((t) => t.type_code === id.model) ? id.model : ''
  deviceAddConfirm.value = {
    position_code: '', owner: '', model_class: model, display_name: '',
    note: (row.com_name || row.tty_name || ('COM' + row.slot)) + '@' + (row.node_name || row.node_id),
    share_scope: 'shared', allowed_emails: [], allowed_agent_labels: [],
  }
  deviceAddAgentInfo.value = {}
  deviceAddAgentSeen.value = new Set()
  deviceAddAgentAuto.value = new Set()
  deviceAddStep.value = 2
}

function onDeviceAddModeChange(mode) {
  if (mode === 'serial') loadSerialAddResources()
}

async function runDiscovery() {  discovering.value = true
  try {
    const nets = discoveryNetworks.value.split(',').map((s) => s.trim()).filter(Boolean)
    const r = await api('/api/devices/discover', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(nets.length ? { networks: nets } : {}),
    })
    discoveryResults.value = r.devices || []
    ElMessage.success('发现 ' + r.found + ' 台设备（扫描 ' + r.total_hosts + ' 个 IP）')
  } catch (e) { ElMessage.error(e.message) } finally { discovering.value = false }
}

function pickDiscovered(row) {
  if (!row.form_id) { ElMessage.error(row.error || '该设备无可用表单，请重新探测'); return }
  deviceAddProbe.value = {
    form_id: row.form_id,
    probe: row.probe,
    identity_match: row.identity_match,
  }
  deviceAddConfirm.value = {
    position_code: '',
    owner: '',
    model_class: row.probe?.model || '',
    display_name: '',
    note: '',
    share_scope: 'shared',
    allowed_emails: [],
    allowed_agent_labels: [],
  }
  deviceAddAgentInfo.value = {}
  deviceAddAgentSeen.value = new Set()
  deviceAddAgentAuto.value = new Set()
  deviceAddStep.value = 2
}

async function submitDeviceProbe() {
  if (!deviceAddForm.value.ip.trim()) { ElMessage.error('请填写设备 IP'); return }
  deviceAddProbing.value = true
  try {
    const r = await api('/api/devices/probe', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ip: deviceAddForm.value.ip.trim(),
        port: deviceAddForm.value.port || 5555,
        hint_model: deviceAddForm.value.hint_model || null,
      }),
    })
    deviceAddProbe.value = r
    // v0.29.2：探测/提示得到的机型未必已在字典里；未注册就留空，让用户从下拉选，
    // 否则提交后会以 UNKNOWN_MODEL 失败（"机型 xxx 不在机型字典中"）。
    const probeModel = r.probe?.model || deviceAddForm.value.hint_model || ''
    const registered = enabledProductTypes.value.some((t) => t.type_code === probeModel)
    deviceAddConfirm.value.model_class = registered ? probeModel : ''
    if (probeModel && !registered) {
      ElMessage.warning(
        '探测到机型 ' + probeModel + ' 未注册：请先在「设置 → 设备类型」新增/派生该机型，或从下拉改选已有机型',
      )
    }
    deviceAddStep.value = 2
  } catch (e) { ElMessage.error(e.message) } finally { deviceAddProbing.value = false }
}

async function submitSerialDevice() {
  if (!serialAddPick.value) { ElMessage.error('请选择一路串口'); return }
  if (!deviceAddConfirm.value.position_code.trim()) { ElMessage.error('请填写位置'); return }
  if (!deviceAddConfirm.value.owner.trim()) { ElMessage.error('请填写负责人'); return }
  deviceAddSaving.value = true
  try {
    const id = serialIdentity(serialAddPick.value)
    const r = await api('/api/wirelog/nodes/' + serialAddPick.value.node_id
      + '/slots/' + serialAddPick.value.slot + '/create-device', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        owner: deviceAddConfirm.value.owner,
        position_code: deviceAddConfirm.value.position_code,
        display_name: deviceAddConfirm.value.display_name || null,
        model_class: deviceAddConfirm.value.model_class || null,
        mac: id.mac || null, sn: id.sn || null, ip: id.ip || null,
        share_scope: deviceAddConfirm.value.share_scope || 'shared',
        allowed_emails: deviceAddConfirm.value.allowed_emails || [],
        allowed_agent_labels: deviceAddConfirm.value.allowed_agent_labels || [],
      }),
    })
    ElMessage.success(r.result === 'existing'
      ? '该串口已归到现有设备 ' + r.device_id
      : '设备已从串口创建：' + r.device_id)
    deviceAddVisible.value = false
    loadDevices()
    loadComresBundles().catch(() => {})
  } catch (e) { ElMessage.error(e.message) } finally { deviceAddSaving.value = false }
}

async function submitDeviceRegister() {
  if (!deviceAddConfirm.value.position_code.trim()) { ElMessage.error('请填写位置'); return }
  if (!deviceAddConfirm.value.owner.trim()) { ElMessage.error('请填写负责人'); return }
  deviceAddSaving.value = true
  try {
    const r = await api('/api/devices/register', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        form_id: deviceAddProbe.value.form_id,
        position_code: deviceAddConfirm.value.position_code,
        owner: deviceAddConfirm.value.owner,
        model_class: deviceAddConfirm.value.model_class || null,
        display_name: deviceAddConfirm.value.display_name || null,
        note: deviceAddConfirm.value.note || null,
        share_scope: deviceAddConfirm.value.share_scope,
        allowed_emails: deviceAddConfirm.value.allowed_emails,
        allowed_agent_labels: deviceAddConfirm.value.allowed_agent_labels,
      }),
    })
    ElMessage.success('设备已保存：' + (r.device_id || r.device?.device_id || ''))
    deviceAddVisible.value = false
    loadDevices()
  } catch (e) { ElMessage.error(e.message) } finally { deviceAddSaving.value = false }
}

// v0.26 设备编辑与共享
const deviceEditVisible = ref(false)
const deviceEditSaving = ref(false)
const deviceEditRow = ref(null)
// v0.29.2 编辑弹窗的「允许 Agent」候选（按 allowed_emails 拉取）
const deviceEditAgentInfo = ref({})
const deviceEditAgentSeen = ref(new Set())
const deviceEditAgentAuto = ref(new Set())
const cfgAuditBusy = ref(false)
async function showConfigAudit() {
  cfgAuditBusy.value = true
  try {
    const r = await api('/api/config-audit')
    const lines = []
    lines.push('设备总数 ' + r.total + ' 台，当前在线 ' + r.online + ' 台')
    lines.push('配置指纹 ' + r.fingerprinted + ' 台（占全池 ' + r.coverage.vs_total_pct
      + '%，占在线 ' + r.coverage.vs_online_pct + '%）')
    lines.push('老固件 ' + r.legacy + ' 台，未知 ' + r.unknown + ' 台')
    if (r.duplicate_groups && r.duplicate_groups.length) {
      lines.push('')
      lines.push('⚠ 重复登记 ' + r.duplicate_groups.length + ' 组：')
      r.duplicate_groups.forEach(g => lines.push('  ' + g.join('  <->  ')))
    }
    if (r.mismatches && r.mismatches.length) {
      lines.push('')
      lines.push('⚠ 机型/配置不符 ' + r.mismatches.length + ' 台：')
      r.mismatches.forEach(m => lines.push('  ' + m.device_id + ' [' + (m.model_class || '-') + '] '
        + (m.issues || []).join('；')))
    }
    const defs = Object.keys(r.by_defconfig || {})
    if (defs.length) {
      lines.push('')
      lines.push('配置分布：')
      defs.forEach(k => {
        const v = r.by_defconfig[k]
        lines.push('  ' + k + '：' + v.count + ' 台，' + v.shas.length + ' 种 sha'
          + (v.shas.length > 1 ? '（同配置名不同内容）' : ''))
      })
    }
    const gits = Object.keys(r.git_versions || {})
    if (gits.length) {
      lines.push('')
      lines.push('git 版本：' + Object.entries(r.git_versions).map(([k, v]) => k + '×' + v).join('，'))
    }
    await ElMessageBox.alert(lines.join('\n'), '全池配置体检', {
      customStyle: { whiteSpace: 'pre-line', maxWidth: '600px' },
      confirmButtonText: '知道了',
    })
  } catch (e) {
    ElMessage.error('体检失败：' + (e && e.message ? e.message : e))
  } finally {
    cfgAuditBusy.value = false
  }
}

function cfgTagType(verdict) {
  if (verdict === 'ok' || verdict === 'vendor_release') return 'success'
  if (verdict === 'duplicate') return 'danger'
  if (verdict === 'mismatch_defconfig' || verdict === 'mismatch_model' || verdict === 'eng_build') return 'warning'
  return 'info'
}

function cfgAndroidVerdictLabel(verdict) {
  if (verdict === 'vendor_release') return '量产包'
  if (verdict === 'eng_build') return '调试包'
  return '包性质未知'
}

function cfgEffectiveState(row) {
  const cfg = row && row.config
  if (!cfg) return null
  const kind = (row.os_kind || '').trim()
  // 双保险：legacy「老固件」文案仅归 linux_xos
  if (cfg.state === 'legacy' && kind && kind !== 'linux_xos') return 'not_applicable'
  return cfg.state
}

function baselineTooltipLine(cfg) {
  const bl = cfg && cfg.baseline
  if (!bl || !bl.verdict) return ''
  const tag = bl.baseline_tag || ''
  const v = bl.verdict
  const p = tag ? ('基线 ' + tag + ' · ') : '基线 · '
  if (v === 'no_baseline') return tag ? (p + '无基线') : '无基线'
  if (v === 'unparsable') {
    const dl = bl.device_line || ''
    const why = dl ? ('设备版本线 ' + dl + ' 缺构建号') : '取不到可比对构建号'
    return p + ('无法对齐（' + why + '）')
  }
  if (v === 'different_line') {
    const dl = bl.device_line || '-'
    const bln = bl.baseline_line || '-'
    return p + ('设备 ' + dl + ' / 基线 ' + bln + ' · 非同一版本线，构建号不可比')
  }
  if (v === 'latest' || v === 'match') return p + '最新/一致'
  if (v === 'behind') {
    const d = bl.delta != null ? ('落后 ' + bl.delta + ' 个构建') : '落后'
    return p + d
  }
  if (v === 'ahead') {
    const d = bl.delta != null ? ('高于 Daily ' + bl.delta + ' 个构建') : '高于 Daily'
    return p + d + '（可能不是同一编号体系，需人工确认）'
  }
  if (v === 'drift') return p + '漂移'
  return tag ? ('基线 ' + tag) : ''
}

function baselineBadge(row) {
  const bl = row && row.config && row.config.baseline
  if (!bl || !bl.verdict) return null
  const v = bl.verdict
  if (v === 'latest' || v === 'match') return { label: '一致', type: 'success' }
  if (v === 'behind') return { label: '落后', type: 'warning' }
  if (v === 'drift') return { label: '漂移', type: 'warning' }
  if (v === 'ahead') return { label: '高于 Daily', type: 'info' }
  if (v === 'different_line') return { label: '非同一版本线', type: 'info' }
  if (v === 'unparsable') return { label: '无法对齐', type: 'info' }
  if (v === 'no_baseline') return { label: '无基线', type: 'info' }
  return null
}

function cfgTooltip(cfg, row) {
  if (!cfg) return ''
  const kind = (row && row.os_kind) || ''
  const state = cfgEffectiveState(row || { config: cfg, os_kind: kind })
  if (state === 'not_applicable') {
    const blLine = baselineTooltipLine(cfg)
    return blLine
      ? ('该品类无工程配置指纹概念（' + (kind || 'unknown') + '）\n' + blLine)
      : ('该品类无工程配置指纹概念（' + (kind || 'unknown') + '）')
  }
  if (state === 'unknown') {
    let base = '待识别固件类型后再采集配置'
    if (kind === 'android') base = '未采集（getprop / build_config）'
    if (kind === 'linux_xos') base = '未采集（/etc/build-info）'
    const blLine = baselineTooltipLine(cfg)
    return blLine ? (base + '\n' + blLine) : base
  }
  if (kind === 'android' && state === 'fingerprinted') {
    const bc = cfg.build_config || (row && row.build_config) || {}
    const parts = []
    if (bc.brand) parts.push('brand: ' + bc.brand)
    if (bc.device) parts.push('device: ' + bc.device)
    if (bc.platform) parts.push('platform: ' + bc.platform)
    if (bc.build_type) parts.push('build_type: ' + bc.build_type)
    if (bc.build_id) parts.push('build_id: ' + bc.build_id)
    if (cfg.sha8) parts.push('family: ' + cfg.sha8)
    if (cfg.issues && cfg.issues.length) parts.push('⚠ ' + cfg.issues.join('；'))
    const blLine = baselineTooltipLine(cfg)
    if (blLine) parts.push(blLine)
    return parts.join('\n') || 'Android build_config'
  }
  const parts = []
  if (cfg.defconfig) parts.push('defconfig: ' + cfg.defconfig)
  if (cfg.sha8) parts.push('sha256: ' + cfg.sha8)
  if (cfg.git) parts.push('git: ' + cfg.git)
  if (cfg.built_at) parts.push('构建: ' + cfg.built_at + (cfg.host ? ' @' + cfg.host : ''))
  if (cfg.issues && cfg.issues.length) parts.push('⚠ ' + cfg.issues.join('；'))
  const blLine = baselineTooltipLine(cfg)
  if (blLine) parts.push(blLine)
  return parts.join('\n')
}

function cfgCellLabel(row) {
  const state = cfgEffectiveState(row)
  const cfg = row && row.config
  if (!cfg || !state) return null
  if (state === 'fingerprinted') {
    if ((row.os_kind || '') === 'android') return cfgAndroidVerdictLabel(cfg.verdict)
    return cfg.defconfig_short || '?'
  }
  if (state === 'legacy') return '老固件'
  if (state === 'not_applicable') return '不适用'
  if (state === 'unknown') return '未采集'
  return null
}

function canEditDevice(row) {
  if (!me.value) return false
  if (me.value.role === 'admin') return true
  if (row.registered_by === me.value.email) return true
  // v0.54.45：restricted 名单命中的被授权使用者也可编辑（名称/责任人/位置/IP/ADB 端口）
  if (row.share_scope === 'restricted' && Array.isArray(row.allowed_emails)) {
    const myEmail = String(me.value.email || '').trim().toLowerCase()
    if (myEmail && row.allowed_emails.map(e => String(e || '').trim().toLowerCase()).includes(myEmail)) return true
  }
  return false
}
/** v0.54.45：共享方式/锁定等管理面字段，仅 admin 或注册者可见可改 */
function canManageDevicePolicy(row) {
  return !!me.value && (me.value.role === 'admin' || row.registered_by === me.value.email)
}
/** v0.54.28：任意已登录用户可手动探测（与编辑/删除权限解耦） */
function canProbeDevice() {
  return !!me.value
}
function openDeviceEdit(row) {
  if (!contacts.value.length) loadContacts()
  deviceEditAgentInfo.value = {}
  deviceEditAgentSeen.value = new Set()
  deviceEditAgentAuto.value = new Set()
  deviceEditRow.value = {
    device_id: row.device_id,
    registered_by: row.registered_by || '',
    display_name: row.display_name || '',
    owner: row.owner || '',
    position_code: row.position_code || '',
    model_class: row.model_class || '',
    ip: row.ip || '',
    adb_port: row.adb_port || 5555,
    mac: row.mac || '',
    share_scope: row.share_scope || 'shared',
    allowed_emails: Array.isArray(row.allowed_emails) ? [...row.allowed_emails] : [],
    allowed_agent_labels: Array.isArray(row.allowed_agent_labels) ? [...row.allowed_agent_labels] : [],
    locked: !!row.locked,
    locked_reason: row.locked_reason || '',
    last_probe_at: row.last_probe_at || null,
    last_seen_at: row.last_seen_at || null,
  }
  deviceEditVisible.value = true
}
async function submitDeviceEdit() {
  const f = deviceEditRow.value
  // v0.54.45：按当前用户权限组装 changes，不给后端送无权字段（避免 403 拖累其它字段）
  const isAdmin = me.value.role === 'admin'
  const canManagePolicy = canManageDevicePolicy(f)
  const changes = {
    display_name: f.display_name, owner: f.owner, position_code: f.position_code,
    ip: f.ip, adb_port: Number(f.adb_port),
  }
  if (canManagePolicy) {
    changes.share_scope = f.share_scope
    changes.locked = !!f.locked
    changes.locked_reason = f.locked_reason || ''
    if (f.share_scope === 'restricted') {
      changes.allowed_emails = f.allowed_emails
      changes.allowed_agent_labels = f.allowed_agent_labels
    }
  }
  if (isAdmin) {
    changes.model_class = f.model_class || null
    changes.mac = f.mac
  }
  deviceEditSaving.value = true
  try {
    await api('/api/devices/' + encodeURIComponent(f.device_id), {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(changes),
    })
    ElMessage.success('设备已更新')
    deviceEditVisible.value = false
    loadDevices()
  } catch (e) { ElMessage.error(e.message) } finally { deviceEditSaving.value = false }
}

// ---- v0.29.2 指定名单「允许 Agent」自动联动 ----
function normalizeAllowedEmails(list) {
  const out = []
  for (const item of (list || [])) {
    const email = String(item || '').trim().toLowerCase()
    if (email && !out.includes(email)) out.push(email)
  }
  return out
}

async function fetchAgentInfo(emails) {
  if (!emails.length) return {}
  const r = await api('/api/principals/agent-options', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ emails }),
  })
  const map = {}
  for (const item of (r.items || [])) {
    const key = String(item.email || '').trim().toLowerCase()
    if (key) map[key] = item
  }
  return map
}

function pickAgentOptions(infoMap, emails) {
  const options = new Set()
  for (const email of normalizeAllowedEmails(emails)) {
    for (const label of (infoMap[email]?.agents || [])) {
      const s = String(label || '').trim()
      if (s) options.add(s)
    }
  }
  return [...options].sort()
}

async function refreshAllowedAgents({ emails, infoRef, seenRef, autoRef, getLabels, setLabels, isStale }) {
  const normalized = normalizeAllowedEmails(emails)
  let info = {}
  try {
    info = await fetchAgentInfo(normalized)
  } catch (e) {
    info = {}
  }
  if (isStale && isStale()) return

  // 计算本次“被移除用户”曾提供的 agent，后续从已选值中清掉，避免残留。
  const current = new Set(normalized)
  const removedLabels = new Set()
  for (const [email, item] of Object.entries(infoRef.value || {})) {
    if (current.has(email)) continue
    for (const label of (item?.agents || [])) {
      const s = String(label || '').trim()
      if (s) removedLabels.add(s)
    }
  }

  infoRef.value = info
  const offered = new Set(pickAgentOptions(info, normalized))
  const auto = new Set()
  for (const email of normalized) {
    const agents = (info[email]?.agents || []).map((a) => String(a || '').trim()).filter(Boolean)
    // 只有一个有效 agent 时直接自动填入；多个则作为选项交给用户勾选。
    if (agents.length === 1) auto.add(agents[0])
  }

  const prevAuto = autoRef.value || new Set()
  const merged = []
  const push = (label) => {
    const s = String(label || '').trim()
    if (s && !merged.includes(s)) merged.push(s)
  }
  for (const label of (getLabels() || [])) {
    const s = String(label || '').trim()
    if (!s || prevAuto.has(s)) continue
    // 之前由已移除用户提供、且当前候选里没有的 agent 一并清掉。
    if (removedLabels.has(s) && !offered.has(s)) continue
    push(s)
  }
  for (const label of auto) push(label)

  setLabels(merged)
  autoRef.value = auto
  seenRef.value = offered
}

const deviceAddAgentOptions = computed(() =>
  pickAgentOptions(deviceAddAgentInfo.value, deviceAddConfirm.value.allowed_emails)
)
const deviceEditAgentOptions = computed(() =>
  pickAgentOptions(deviceEditAgentInfo.value, deviceEditRow.value?.allowed_emails || [])
)

let deviceAddAgentSeq = 0
watch(
  [() => deviceAddConfirm.value.allowed_emails, () => deviceAddConfirm.value.share_scope],
  async ([emails, scope]) => {
    if (scope !== 'restricted') { deviceAddAgentSeq += 1; return }
    const seq = ++deviceAddAgentSeq
    await refreshAllowedAgents({
      emails,
      infoRef: deviceAddAgentInfo,
      seenRef: deviceAddAgentSeen,
      autoRef: deviceAddAgentAuto,
      getLabels: () => deviceAddConfirm.value.allowed_agent_labels,
      setLabels: (v) => { deviceAddConfirm.value.allowed_agent_labels = v },
      isStale: () => seq !== deviceAddAgentSeq,
    })
  },
  { deep: true }
)

let deviceEditAgentSeq = 0
watch(
  [() => deviceEditRow.value?.allowed_emails, () => deviceEditRow.value?.share_scope],
  async ([emails, scope]) => {
    if (!deviceEditRow.value || scope !== 'restricted') { deviceEditAgentSeq += 1; return }
    const seq = ++deviceEditAgentSeq
    await refreshAllowedAgents({
      emails,
      infoRef: deviceEditAgentInfo,
      seenRef: deviceEditAgentSeen,
      autoRef: deviceEditAgentAuto,
      getLabels: () => deviceEditRow.value.allowed_agent_labels,
      setLabels: (v) => { if (deviceEditRow.value) deviceEditRow.value.allowed_agent_labels = v },
      isStale: () => seq !== deviceEditAgentSeq,
    })
  },
  { deep: true }
)

const productTypes = ref([])
const ptEditDialog = ref(false)
const ptEditRow = ref({
  type_code: '', display_name: '', has_screen: false, has_led: false, serial_count: 1, adb_port: 5555,
  model_pattern: '', defconfig: '', sdk_repo_cmd: '', build_cmd: '', image_path: '', notes: '',
  chip_model: '', float_abi: 'auto', has_fpu: false, build_server_id: null, new_type_code: '',
  flash_method: 'db', feature_filter: [], db_project_name: '', db_features: [], db_probing: false,
})

// 版本信息在挂载/登录后加载；1.2.7 起侧栏标题旁与「系统设置」各展示一处（同一 versionLabel）
const versionInfo = ref(null)
// 版本号三态：loading 显示 v…，ok 显示实际版本，error 显示 v?（绝不渲染半截 v）
// 1.2.8：loading 超过 3s 自动降级为 v?，禁止无限 v…
const versionLoadState = ref('loading')
const VERSION_LOADING_TIMEOUT_MS = 3000
let versionLoadTimer = null
const versionLabel = computed(() => {
  if (versionLoadState.value === 'loading') return { text: 'v…', title: '正在获取版本号' }
  const v = versionInfo.value && String(versionInfo.value.version || '').trim()
  if (versionLoadState.value === 'ok' && v) return { text: `v${v}`, title: '' }
  return { text: 'v?', title: '版本号获取失败' }
})
/** 侧栏账号：name 空或与 email 相同（忽略大小写/空白）时只显示一行邮箱 */
const userDisplay = computed(() => {
  const email = String((me.value && me.value.email) || '').trim()
  const name = String((me.value && me.value.name) || '').trim()
  const showName = !!(name && name.toLowerCase() !== email.toLowerCase())
  return { email, name, showName }
})
const healthInfo = ref(null)
const ptCreateDialog = ref(false)
const ptCreateForm = ref(null)
const ptAllowIncomplete = ref(false)
const ptCreateSaving = ref(false)
const ptCreateRow = ref({
  type_code: '', display_name: '', has_screen: false, has_led: false, serial_count: 1,
  adb_port: 5555, model_pattern: '',
  defconfig: '', sdk_repo_cmd: '', build_cmd: '', image_path: '', notes: '',
  chip_model: '', float_abi: 'auto', has_fpu: false, build_server_id: null, copy_from: '',
  flash_method: 'db', feature_filter: [], db_project_name: '', db_features: [], db_probing: false,
})
const ptCreateTitle = ref('新增机型')
const ptCreateRules = computed(() => {
  const req = { required: true, message: '该字段默认必填（可勾选底部「允许不完整」放开）', trigger: 'blur' }
  return ptAllowIncomplete.value
    ? { type_code: [{ required: true, message: 'type_code 必填', trigger: 'blur' }] }
    : {
        type_code: [{ required: true, message: 'type_code 必填', trigger: 'blur' }],
        defconfig: [req], sdk_repo_cmd: [req], build_cmd: [req],
        image_path: [req],
      }
})
function parseFeatureFilter(raw) {
  if (Array.isArray(raw)) return raw.map((x) => String(x).trim()).filter(Boolean)
  if (raw == null || raw === '') return []
  if (typeof raw === 'string') {
    try {
      const parsed = JSON.parse(raw)
      if (Array.isArray(parsed)) return parsed.map((x) => String(x).trim()).filter(Boolean)
    } catch (e) { /* 失败回退空数组 */ }
    return []
  }
  return []
}
function ptFlashPayload(row) {
  const dbName = (row.db_project_name || '').trim()
  const ff = Array.isArray(row.feature_filter) ? row.feature_filter.filter(Boolean) : []
  return {
    flash_method: row.flash_method || 'db',
    db_project_name: dbName || null,
    feature_filter: ff.length ? JSON.stringify(ff) : null,
  }
}
async function probeDbFeatures(targetRow) {
  const spec = (targetRow.db_project_name || '').trim()
  if (!spec) { ElMessage.warning('请先填写 DB 路径'); return }
  targetRow.db_probing = true
  try {
    const r = await api('/api/product-types/db-features?spec=' + encodeURIComponent(spec))
    if (r && r.error) {
      ElMessage.error(r.error)
      targetRow.db_features = []
      return
    }
    targetRow.db_features = (r && Array.isArray(r.features)) ? r.features : []
    ElMessage.success('探测到 ' + targetRow.db_features.length + ' 个候选特征')
  } catch (e) {
    ElMessage.error(e.message)
    targetRow.db_features = []
  } finally {
    targetRow.db_probing = false
  }
}

// 运行时 base：反代子路径（如 /tres201/）下 API / 静态资源 / 跨页跳转的唯一来源。
// 不再依赖 vite BASE_URL（'./' 对 window.open 与 public/ 手写页无效）。
function apiUrl(path) {
  return new URL(appUrl(path, window.location.pathname), window.location.origin).href
}
function apiErrorDetail(j, status) {
  const d = j && j.detail
  if (d == null) return String(status)
  if (typeof d === 'string') return d
  if (typeof d === 'object') {
    if (d.message) return d.code ? (d.code + ': ' + d.message) : d.message
    if (d.detail && typeof d.detail === 'string') return d.detail
    try { return JSON.stringify(d) } catch (e) { return String(status) }
  }
  return String(d)
}

async function api(path, opts) {
  const r = await fetch(apiUrl(path), { credentials: 'include', ...opts })
  if (!r.ok) {
    let detail = String(r.status)
    let body = null
    try {
      const j = await r.json()
      body = j
      detail = apiErrorDetail(j, r.status)
    } catch (e) { /* ignore */ }
    if (r.status === 401 && me.value && !path.startsWith('/api/auth/')) me.value = null
    const err = new Error(detail)
    err.status = r.status
    err.path = path
    const d = body && body.detail
    if (d && typeof d === 'object') {
      err.code = d.code || null
      err.detail = d.detail || null
      err.apiMessage = d.message || null
    }
    throw err
  }
  return r.json()
}

async function loadDashboard() { dashboard.value = await api('/api/dashboard') }
let devicesReqSeq = 0
async function loadDevices() {
  const seq = ++devicesReqSeq
  try {
    const list = await api('/api/devices')
    if (seq !== devicesReqSeq) return // 已有更新的请求在飞，丢弃旧响应，避免旧数据覆盖新数据
    const arr = Array.isArray(list) ? list : (list && Array.isArray(list.items) ? list.items : [])
    devices.value = arr.map(d => d.review && d.status === 'available'
      ? { ...d, status: 'pending' } : d)
    if (!arr.length) ElMessage.warning('设备列表返回为空，请稍后重试或检查登录状态')
  } catch (e) {
    ElMessage.error('设备列表加载失败：' + e.message)
  }
}
// UTC ISO -> 本地时区可读时间。无时区后缀的 naive UTC 先补 Z，避免被当成本地时间。
function parseUtcDate(iso) {
  if (!iso) return null
  let s = String(iso)
  if (!/[zZ]$/.test(s) && !/[+-]\d{2}:?\d{2}$/.test(s)) s += 'Z'
  const d = new Date(s)
  return isNaN(d.getTime()) ? null : d
}
function formatLocal(iso) {
  if (!iso) return '-'
  const d = parseUtcDate(iso)
  return d ? d.toLocaleString() : iso
}
function formatLocalHm(iso) {
  if (!iso) return '-'
  const d = parseUtcDate(iso)
  // 1.2.7：统一 24 小时制（此前跟系统 locale 走，中文环境会显示 12:51 PM）
  return d ? d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false }) : iso
}
/** 相对时间：3 分钟前 / 1 小时前 / 从未 */
function formatRelative(iso) {
  const d = parseUtcDate(iso)
  if (!d) return '从未'
  const sec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000))
  if (sec < 60) return '刚刚'
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`
  if (sec < 86400 * 30) return `${Math.floor(sec / 86400)} 天前`
  return formatLocal(iso)
}
/** COMRes 心跳年龄：38 秒前 / 4 分钟前 / 1 小时前 */
function formatHeartbeatAge(row) {
  let sec = row && row.heartbeat_age_s
  if (sec == null && row && row.last_heartbeat_at) {
    const d = parseUtcDate(row.last_heartbeat_at)
    if (d) sec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000))
  }
  if (sec == null || Number.isNaN(sec)) return '—'
  sec = Math.max(0, Math.floor(sec))
  if (sec < 60) return `${sec} 秒前`
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`
  return `${Math.floor(sec / 86400)} 天前`
}
function wlHeartbeatTimedOut(row) {
  if (!row) return false
  if (row.status === 'stale' || row.status === 'offline') return true
  if (row.heartbeat_age_s != null && row.heartbeat_timeout_s != null) {
    return Number(row.heartbeat_age_s) > Number(row.heartbeat_timeout_s)
  }
  return false
}
function deviceProbeAt(row) {
  return (row && row.last_probe_at) || null
}
/** 探测来源：设备行无独立 source 字段时不伪造，仅在有 last_probe_at 时标注「探测记录」 */
function deviceProbeSource(row) {
  if (!row) return ''
  if (row.last_probe_at) return '探测记录'
  return ''
}
function humanBytes(n) {
  if (n == null) return '-'
  if (n < 1024) return n + ' B'
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB'
  return (n / 1024 / 1024).toFixed(2) + ' MB'
}
const downloadName = computed(() => (screenshotMeta.value && screenshotMeta.value.file_name) || 'screenshot.jpg')

// v0.24：管理员对设备截图，成功后用 el-image 弹窗预览（含元数据/下载/重新截图/旋转）
async function takeScreenshot(row) {
  screenshotBusy.value = row.device_id
  try {
    const r = await api('/api/devices/' + encodeURIComponent(row.device_id) + '/screenshot', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ quality: 60, rotate: screenshotRotate.value }),
    })
    screenshotDeviceId.value = row.device_id
    screenshotUrl.value = apiUrl('/api/screenshots/' + encodeURIComponent(r.file_name))
    screenshotMeta.value = r
    screenshotVisible.value = true
    ElMessage.success('截图成功：' + r.file_name)
  } catch (e) {
    ElMessage.error(e.message || '截图失败')
  } finally {
    screenshotBusy.value = ''
  }
}

// v0.54.36：COMRes 自动占位设备忽略名单（tombstone）
const tombDialog = ref(false)
const tombLoading = ref(false)
const tombQuery = ref('')
const tombItems = ref([])

// 0.54.40：忽略名单分设备级 / 端口级两组
const tombDeviceItems = computed(() => tombItems.value.filter((t) => (t.kind || 'device') === 'device'))
const tombPortItems = computed(() => tombItems.value.filter((t) => t.kind === 'port'))

async function loadTombstones() {
  tombLoading.value = true
  try {
    const r = await api('/api/comres/tombstones?q=' + encodeURIComponent(tombQuery.value.trim()))
    tombItems.value = r.items || []
  } catch (e) { ElMessage.error(e.message || '加载忽略名单失败') }
  finally { tombLoading.value = false }
}

function openTombDialog() {
  tombDialog.value = true
  tombQuery.value = ''
  loadTombstones()
}

async function restoreTombstone(row) {
  try {
    await ElMessageBox.confirm(
      `恢复「${row.match_key}」的自动登记？下一轮心跳才会重建设备。`,
      '恢复自动登记',
      { type: 'warning', confirmButtonText: '恢复', cancelButtonText: '取消' },
    )
    await api('/api/comres/tombstones/' + encodeURIComponent(row.match_key), { method: 'DELETE' })
    ElMessage.success('已恢复，等待下一轮心跳重建')
    await loadTombstones()
  } catch (e) {
    if (e !== 'cancel') ElMessage.error(e.message || '恢复失败')
  }
}

function comresOriginTip(row) {
  const origin = (row && row.eng_config && row.eng_config.comres_origin) || {}
  const parts = []
  if (origin.node_id) parts.push('节点 ' + origin.node_id)
  if (origin.com_name) parts.push('端口 ' + origin.com_name)
  if (origin.usb_serial) parts.push('适配器 ' + origin.usb_serial)
  if (row && row.last_seen_at) parts.push('上次可见 ' + row.last_seen_at)
  return parts.length ? parts.join(' · ') : '无来源端口记录'
}

/** 1.0.1：忽略此设备（按 MAC/SN）——只写设备级 tombstone，跨端口生效 */
async function ignoreDeviceByIdentity(row) {
  try {
    await ElMessageBox.confirm(
      `按 MAC/SN 忽略「${row.device_id}」（${row.display_name || ''}）。`
        + '此后任意端口探测到同一身份都不再自动建档；不会删除历史记录，可在忽略名单恢复。'
        + '本操作不忽略来源端口（其它板插同一口仍可建档）。',
      '忽略此设备（按 MAC/SN）',
      { type: 'warning', confirmButtonText: '忽略此设备', cancelButtonText: '取消' },
    )
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '操作失败')
    return
  }
  try {
    // ignore_port=true → 域函数 include_port=false，只写设备级
    await api('/api/devices/' + encodeURIComponent(row.device_id) + '?ignore_port=true', { method: 'DELETE' })
    ElMessage.success('已按 MAC/SN 忽略，可在忽略名单恢复')
    await loadDevices()
  } catch (e) {
    ElMessage.error(e.message || '操作失败')
  }
}

async function removeDevice(row) {
  const placeholder = isComresPlaceholder(row)
  if (placeholder) {
    // 1.0.1：占位列表改走「忽略此设备 / 忽略此端口」；彻底移除仍可从详情页触发
    return ignoreDeviceByIdentity(row)
  }
  try {
    await ElMessageBox.confirm(
      `确定移除设备「${row.device_id}」（${row.ip || ''}）？将注销并从设备列表隐藏；`
        + '若该设备仍有活动租约，会先标记待下架、租约结束后自动摘除。',
      '移除设备',
      { type: 'warning', confirmButtonText: '移除', cancelButtonText: '取消' },
    )
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '操作失败')
    return
  }
  try {
    await api('/api/devices/' + encodeURIComponent(row.device_id), { method: 'DELETE' })
    ElMessage.success('设备已移除')
    await loadDevices()
  } catch (e) {
    ElMessage.error(e.message || '操作失败')
  }
}

// 0.54.41 / 1.0.1：占位彻底移除（硬删 + 设备级与端口级忽略），admin only
async function purgeDevice(row) {
  try {
    await ElMessageBox.confirm(
      `将删除设备「${row.device_id}」（${row.display_name || ''}）及其串口/会话记录，`
        + '并按 MAC/SN 与来源端口写入忽略名单（换口也不再自动建档）；审计留档，可在忽略名单分别恢复。',
      '彻底移除（清干净）',
      { type: 'warning', confirmButtonText: '彻底移除', cancelButtonText: '取消' },
    )
  } catch (e) { return }
  try {
    await api('/api/devices/' + encodeURIComponent(row.device_id) + '/purge', { method: 'DELETE' })
    ElMessage.success('已彻底移除；设备身份与端口均已加入忽略名单')
    await loadDevices()
    if (devicePage.value && devicePage.value.device_id === row.device_id) {
      backToDeviceCenter()
    }
  } catch (e) {
    ElMessage.error(e.message || '彻底移除失败')
  }
}

// 0.54.40 / 1.0.1：忽略此端口（仅端口级 tombstone，不影响其它口）
async function ignoreDevicePort(row) {
  const origin = (row && row.eng_config && row.eng_config.comres_origin) || {}
  if (!origin.node_id) {
    ElMessage.error('未记录来源端口，无法忽略该端口（可到忽略名单手动登记）')
    return
  }
  try {
    await ElMessageBox.confirm(
      `忽略此端口：节点 ${origin.node_id} · COM ${origin.com_name || '?'} · 适配器 ${origin.usb_serial || '未知'}。`
        + '该 USB 口换板/换 MAC 也不再自动登记；其它端口不受影响。可在忽略名单恢复。',
      '忽略此端口',
      { type: 'warning', confirmButtonText: '忽略此端口', cancelButtonText: '取消' },
    )
    await api('/api/comres/tombstones/port', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ node_id: origin.node_id, com_name: origin.com_name || '', usb_serial: origin.usb_serial || '', reason: 'manual' }),
    })
    ElMessage.success('已忽略此端口，可在忽略名单恢复')
  } catch (e) {
    if (e !== 'cancel') ElMessage.error(e.message || '操作失败')
  }
}

// 重新截图：按当前所选 rotate 调用 POST，刷新 el-image 与元数据
async function retakeScreenshot() {
  if (!screenshotDeviceId.value) { ElMessage.error('缺少设备 ID，无法重新截图'); return }
  retaking.value = true
  try {
    const r = await api('/api/devices/' + encodeURIComponent(screenshotDeviceId.value) + '/screenshot', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ quality: 60, rotate: screenshotRotate.value }),
    })
    screenshotUrl.value = apiUrl('/api/screenshots/' + encodeURIComponent(r.file_name))
    screenshotMeta.value = r
    ElMessage.success('重新截图成功：' + r.file_name)
    if (screenshotHistoryVisible.value) loadScreenshotHistory(screenshotDeviceId.value)
  } catch (e) {
    ElMessage.error(e.message || '重新截图失败')
  } finally {
    retaking.value = false
  }
}

// 截图历史（设备表入口）
// v0.28：手动探测（单体 / 批量待检·离线）
const probeBusy = ref('')
const probeOsBusy = ref('')
const probeBatchBusy = ref('')
function firmwareProbeHint(r) {
  const fw = r && r.firmware
  if (!fw) return ''
  const fam = fw.fw_family_label || ''
  const ver = fw.os_version || ''
  if (fam) return ` · [${fam}]${ver ? ' ' + ver : ''}`
  if (fw.os_kind) return ` · ${osKindLabel(fw.os_kind)}`
  return ''
}

async function probeOne(row) {
  if (probeBusy.value) return
  probeBusy.value = row.device_id
  try {
    const r = await api(`/api/devices/${row.device_id}/probe`, { method: 'POST' })
    const why = r.last_probe_error ? ` — ${r.last_probe_error}` : ''
    const fwHint = firmwareProbeHint(r)
    if (r.promoted) ElMessage.success(`探测成功：${r.level}，已转正为可用${fwHint}`)
    else if (r.demoted) ElMessage.warning(`探测失败：${r.level}，已置为不可用（${r.status}）${why}`)
    else if (r.level === 'L3') ElMessage.success(`探测成功 ${r.level}${fwHint}`)
    else ElMessage.warning((r.note || `探测完成：${r.level || '失败'}，仍为 ${r.status}`) + why)
    await loadDevices()
    if (devicePage.value && devicePage.value.device_id === row.device_id) {
      await refreshDevicePage()
      await loadDeviceCaps()
    }
  } catch (e) { ElMessage.error(e.message) } finally { probeBusy.value = '' }
}
async function probeBatch(scope) {
  if (probeBatchBusy.value) return
  // 只探「当前品类 + 当前筛选」下的设备，避免按钮计数与实际探测范围不一致
  const targets = detailBaseDevices.value.filter((d) => d.status === scope)
  if (!targets.length) { ElMessage.info('当前没有可探测的设备'); return }
  const ids = targets.slice(0, 20).map((d) => d.device_id)
  probeBatchBusy.value = scope
  try {
    const r = await api('/api/devices/probe-batch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ device_ids: ids, limit: 20 }),
    })
    const more = targets.length > ids.length ? `（仅前 ${ids.length} 台，共 ${targets.length} 台）` : ''
    const dg = r.demoted ? `，降级 ${r.demoted} 台` : ''
    ElMessage.success(`探测 ${r.scanned} 台，转正 ${r.promoted} 台${dg}，未通过 ${r.failed} 台${more}`)
    await loadDevices()
  } catch (e) { ElMessage.error(e.message) } finally { probeBatchBusy.value = '' }
}
async function openScreenshotHistory(row) {
  screenshotHistoryDevice.value = row.device_id
  screenshotHistoryVisible.value = true
  await loadScreenshotHistory(row.device_id)
}
async function loadScreenshotHistory(deviceId) {
  screenshotHistoryLoading.value = true
  try {
    const r = await api('/api/screenshot-records?device_id=' + encodeURIComponent(deviceId) + '&limit=200')
    screenshotHistory.value = r.items || []
  } catch (e) { ElMessage.error(e.message) } finally { screenshotHistoryLoading.value = false }
}
function previewScreenshotRecord(rec) {
  screenshotDeviceId.value = rec.device_id || ''
  screenshotRotate.value = rec.rotate || 0
  screenshotUrl.value = apiUrl('/api/screenshots/' + encodeURIComponent(rec.file_name))
  screenshotMeta.value = rec
  screenshotVisible.value = true
}
async function deleteScreenshotRecord(rec) {
  try {
    await ElMessageBox.confirm('确定删除这张截图？删除后不可恢复。', '删除截图', { type: 'warning' })
  } catch (e) { return }
  try {
    await api('/api/screenshot-records/' + encodeURIComponent(rec.shot_id), { method: 'DELETE' })
    ElMessage.success('已删除')
    await loadScreenshotHistory(screenshotHistoryDevice.value)
    loadScreenshotStats()
    if (screenshotMeta.value && screenshotMeta.value.file_name === rec.file_name) {
      screenshotVisible.value = false
      screenshotUrl.value = ''
      screenshotMeta.value = null
    }
  } catch (e) { ElMessage.error(e.message) }
}

// 设置-截图存储
async function loadScreenshotStats() {
  try { screenshotStats.value = await api('/api/screenshot-records/stats') } catch (e) { /* ignore */ }
}
async function runScreenshotPrune() {
  screenshotStatsLoading.value = true
  try {
    const r = await api('/api/screenshot-records/prune', { method: 'POST' })
    ElMessage.success('清理完成：保留期删除 ' + r.retention_deleted + ' 张，总数上限删除 ' + r.total_deleted + ' 张，剩余 ' + r.remaining + ' 张')
    loadScreenshotStats()
    if (screenshotHistoryVisible.value) loadScreenshotHistory(screenshotHistoryDevice.value)
  } catch (e) { ElMessage.error(e.message) } finally { screenshotStatsLoading.value = false }
}
function goDevices() {
  active.value = 'devices'
  selectedDeviceType.value = null
  deviceSearch.value = ''
  detailOsKindFilter.value = 'all'
  detailFwFamilyFilter.value = 'all'
  detailStatusTab.value = 'all'
  detailPage.value = 1
  statsFilter.value = null
}
function applyDevicesRouteState(route) {
  const type = route && route.deviceType ? route.deviceType : null
  const status = (route && route.status) || 'all'
  selectedDeviceType.value = type
  deviceSearch.value = type ? deviceSearch.value : ''
  if (!type) {
    detailOsKindFilter.value = 'all'
    detailFwFamilyFilter.value = 'all'
    detailStatusTab.value = 'all'
    detailPage.value = 1
    statsFilter.value = null
    return
  }
  if (type === ALL_DEVICES) {
    statsFilter.value = status === 'all' ? 'all' : status
    detailStatusTab.value = (status === 'all' || status === 'online') ? 'all' : status
  } else {
    statsFilter.value = null
    detailStatusTab.value = status === 'online' ? 'all' : status
  }
}
function applyProductChip(typeCode) {
  if (!typeCode) return
  openDeviceDetail(typeCode, 'all')
}
/** 顶部 chip 点击：「全部」回概况；机型计入本机频度后进入明细 */
function onProductChipClick(chip) {
  if (!chip || chip.type == null || chip.isAll) {
    backToOverview()
    return
  }
  chipUseCounts.value = bumpChipUse(chip.type)
  applyProductChip(chip.type)
}
function onOverflowChipCommand(typeCode) {
  if (!typeCode) return
  chipUseCounts.value = bumpChipUse(typeCode)
  applyProductChip(typeCode)
}
function isProductChipActive(chip) {
  if (!chip) return false
  if (chip.type == null || chip.isAll) return selectedDeviceType.value === null
  return selectedDeviceType.value === chip.type
}
/** 立即巡检：沿用批量探测（pending+offline），再刷新看板数据与设备列表 */
async function triggerPatrolNow() {
  if (patrolBusy.value) return
  patrolBusy.value = true
  try {
    if (me.value && me.value.role === 'admin') {
      const r = await api('/api/devices/probe-batch', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ statuses: ['pending', 'offline'], limit: 20 }),
      })
      ElMessage.success(`巡检完成：探测 ${r.scanned || 0} 台，转正 ${r.promoted || 0} 台，未通过 ${r.failed || 0} 台`)
    }
    await Promise.all([loadDashboard(), loadDevices()])
  } catch (e) { ElMessage.error(e.message) } finally { patrolBusy.value = false }
}
function currentCtrlresExtra() {
  const parsed = parseTresRoute(window.location.hash, window.location.pathname)
  if (parsed.page === 'ctrlres') return parsed.extraQuery || {}
  return {}
}
function syncCtrlresHash() {
  if (active.value !== 'ctrlres') return
  navigateAppRoute({
    page: 'ctrlres',
    ctrlresCard: ctrlresCard.value,
    extraQuery: currentCtrlresExtra(),
  }, { replace: true, skipLoad: true })
}

function loadComresForCurrentTab() {
  if (ctrlresCard.value === 'settings') {
    loadPackages()
    loadKnockProjectOptions()
    loadComresAuthSummary()
    loadVersionPolicy()
    loadComresPruneStatus()
  } else if (comresTab.value === 'pool') {
    loadComresResources()
  } else if (comresTab.value === 'bundles') {
    loadComresBundles()
  } else {
    loadWlNodes()
    loadComresResources()
  }
}

function enterComRes() {
  ctrlresCard.value = 'comres'
  loadComresForCurrentTab()
  startComresPoll()
  kickComresRefresh()
}

function onCtrlresCardChange(name) {
  const card = name === 'powerres' ? 'powerres' : name === 'settings' ? 'settings' : 'comres'
  ctrlresCard.value = card
  const next = { page: 'ctrlres', ctrlresCard: card, extraQuery: currentCtrlresExtra() }
  if (hashesEquivalent(window.location.hash, buildTresHash(next))) {
    if (card === 'powerres') enterPowerRes()
    else if (card === 'settings') loadComresForCurrentTab()
    else enterComRes()
    return
  }
  navigateAppRoute(next)
}

let applyingAppRoute = false
let lastAppliedHash = ''
let tresHistoryDepth = 0
let ignoreNextHashChange = false

function locationUrl(hash) {
  return window.location.pathname + window.location.search + (hash || '')
}

function writeAppHistory(hash, replace) {
  const url = locationUrl(hash)
  const state = { tresNav: true, hash }
  if (replace) history.replaceState(state, '', url)
  else {
    history.pushState(state, '', url)
    tresHistoryDepth += 1
  }
  lastAppliedHash = String(window.location.hash || '')
}

function applyParsedRouteState(route) {
  if (!route || route.passthrough) return
  if (route.page === 'device' && route.deviceId) {
    active.value = 'device'
    devicePageId.value = route.deviceId
    return
  }
  devicePageId.value = ''
  if (route.page !== 'device') {
    devicePage.value = null
    devicePageError.value = ''
  }
  active.value = route.page || 'devices'
  if (route.page === 'devices') applyDevicesRouteState(route)
  if (route.page === 'ctrlres') {
    ctrlresCard.value = route.ctrlresCard || 'comres'
  }
  if (route.page === 'scheduling') {
    schedulingTab.value = route.schedulingTab || 'leases'
  }
}

async function loadAppRoute(route) {
  if (!route || route.passthrough) return
  const page = route.page
  if (page !== 'ctrlres') stopComresPoll()
  if (page === 'devices') {
    loadDevices()
    loadDashboard()
    loadComresResources()
  } else if (page === 'scheduling') {
    loadQueue(); loadAnomalies(); loadNotices(); loadPatrol()
  } else if (page === 'onboarding') {
    loadContacts()
  } else if (page === 'credentials') {
    loadCredentials()
  } else if (page === 'ctrlres') {
    if (route.ctrlresCard === 'powerres') enterPowerRes()
    else if (route.ctrlresCard === 'settings') loadComresForCurrentTab()
    else enterComRes()
    if (!(devices.value || []).length) loadDevices()
  } else if (page === 'settings') {
    loadSettings(); loadProductTypes(); loadContacts(); loadSmtp(); loadAudit(); loadFeedback(); loadBuildServers()
    loadBaselines()
    if (me.value && me.value.role === 'admin') loadScreenshotStats()
  } else if (page === 'device') {
    await enterDevicePage(route.deviceId, { fromRoute: true })
    if (!(devices.value || []).length) loadDevices()
  }
}

/**
 * 把规范路由落到地址栏。普通导航 push；别名/默认路由/同页归一化 replace。
 * skipLoad：调用方已自行更新局部 UI 状态，只同步 URL。
 */
async function navigateAppRoute(partial, opts = {}) {
  const route = {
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
    ...partial,
  }
  route.canonical = buildTresHash(route)
  applyingAppRoute = true
  try {
    if (!opts.skipState) applyParsedRouteState(route)
    const plan = planHistoryWrite(window.location.hash, route, { replace: !!opts.replace || !!route.replace })
    if (plan.mode === 'replace') writeAppHistory(plan.hash, true)
    else if (plan.mode === 'push') writeAppHistory(plan.hash, false)
    else if (!(history.state && history.state.tresNav)) writeAppHistory(plan.hash, true)
    else lastAppliedHash = String(window.location.hash || '')
    if (!opts.skipLoad && me.value) await loadAppRoute(route)
  } finally {
    applyingAppRoute = false
  }
}

/**
 * 解析旧 hash / 深链并进入对应页面。
 * dry=true：只更新 active / ctrlresCard / devicePageId 等路由状态，不触发任何接口加载——
 * 用于未登录时的 boot()，避免登录页阶段就打受保护接口（401 →「COMRes 资源加载失败：未登录」）。
 * 登录成功后由 enterWorkspaceAfterAuth() 再以 dry=false 走一遍真正的加载。
 * fromHistory=true：前进/后退或首次落地，只允许 replace 归一化，不新增历史。
 */
function resolveLegacyRoute(dry = false, fromHistory = false) {
  try {
    let parsed = parseTresRoute(window.location.hash, window.location.pathname)
    if (parsed.passthrough) {
      // 登录扫码 hash 必须留给 PhoneAssist 读取，登录后也不能改写成 #/devices。
      lastAppliedHash = String(window.location.hash || '')
      if (!dry) loadAppRoute(parseTresRoute('#/devices', window.location.pathname))
      return true
    }
    applyingAppRoute = true
    try {
      applyParsedRouteState(parsed)
      const canonical = parsed.canonical || buildTresHash(parsed)
      const cur = String(window.location.hash || '')
      if (cur !== canonical) writeAppHistory(canonical, true)
      else if (!(history.state && history.state.tresNav)) writeAppHistory(canonical, true)
      else lastAppliedHash = cur
    } finally {
      applyingAppRoute = false
    }
    if (!dry) loadAppRoute(parsed)
    return parsed.matched !== false || parsed.page === 'devices'
  } catch (e) { /* ignore */ }
  return false
}

function onBrowserRouteChange(fromPop) {
  if (applyingAppRoute) return
  const hash = String(window.location.hash || '')
  if (!fromPop && ignoreNextHashChange) {
    ignoreNextHashChange = false
    return
  }
  if (hash === lastAppliedHash) return
  if (fromPop) {
    tresHistoryDepth = Math.max(0, tresHistoryDepth - 1)
    ignoreNextHashChange = true
  }
  resolveLegacyRoute(!me.value, true)
}
let leaseRequest = 0
async function loadLeases() {
  const request = ++leaseRequest
  const rows = await api('/api/leases')
  if (request === leaseRequest) leases.value = rows
  if (me.value) {
    const waiting = await api('/api/debug/releasing')
    if (request === leaseRequest) releasingDevices.value = waiting
  } else releasingDevices.value = []
}
watch(schedulingTab, (tab) => {
  if (active.value !== 'scheduling') return
  const next = { page: 'scheduling', schedulingTab: tab || 'leases' }
  if (hashesEquivalent(window.location.hash, buildTresHash(next))) return
  navigateAppRoute(next, { replace: true, skipLoad: true })
})
watch([active, schedulingTab], ([page, tab], _, cleanup) => {
  if (page !== 'scheduling' || !['leases', 'anomaly'].includes(tab)) return
  loadLeases()
  const timer = setInterval(() => {
    if (!document.hidden) loadLeases().catch(() => {})
  }, 15000)
  cleanup(() => clearInterval(timer))
})
function showDebugLease(row) {
  deviceSearch.value = row.device_id
  openDeviceType('__debug__')
  deviceSearch.value = row.device_id
}
async function loadCredentials() { credentials.value = await api('/api/credentials') }
async function loadNotices() { notices.value = await api('/api/notices') }
async function loadPatrol() { patrolRuns.value = await api('/api/patrol/runs') }
async function loadQueue() { queueData.value = await api('/api/queue') }
async function loadAnomalies() { anomalies.value = await api('/api/anomalies') }
function syncSettingsForm(data) {
  if (!data) return
  settingsForm.value = {
    patrol_interval_minutes: data.patrol_interval_minutes,
    pending_patrol_interval_minutes: data.pending_patrol_interval_minutes,
    probe_backend: data.probe_backend || 'real',
    patrol_fail_threshold: data.patrol_fail_threshold,
    holder_concurrency_limit: data.holder_concurrency_limit,
    allow_apply_when_suspect: !!data.allow_apply_when_suspect,
    lease_ttl_minutes: data.lease_ttl_minutes,
    lease_grace_minutes: data.lease_grace_minutes,
    lease_max_minutes: data.lease_max_minutes,
    offer_window_seconds: data.offer_window_seconds,
    credential_valid_days: data.credential_valid_days,
    heartbeat_required: !!data.heartbeat_required,
    heartbeat_interval_minutes: data.heartbeat_interval_minutes,
    heartbeat_miss_grace_minutes: data.heartbeat_miss_grace_minutes,
    screenshot_max_per_device: data.screenshot_max_per_device,
    screenshot_retention_days: data.screenshot_retention_days,
    screenshot_total_max: data.screenshot_total_max,
    screenshot_cleanup_on_release: !!data.screenshot_cleanup_on_release,
    pending_auto_recover_enabled: !!data.pending_auto_recover_enabled,
    pending_knock_eventcode: data.pending_knock_eventcode,
    pending_knock_timeout: data.pending_knock_timeout,
    knock_projects: Array.isArray(data.knock_projects)
      ? data.knock_projects.map((row) => normalizeKnockRow(row))
      : [],
  }
}

function normalizeKnockRow(row) {
  const rawMatch = String((row && row.match) || '').trim().toLowerCase()
  let match = ['type', 'project', 'any'].includes(rawMatch) ? rawMatch : 'project'
  const projectName = String((row && row.project_name) || '').trim()
  const deviceType = String((row && row.device_type) || '').trim()
  // 老写法 project_name='*' → any
  if (match === 'project' && projectName === '*') {
    match = 'any'
  }
  return {
    match,
    device_type: match === 'type' ? deviceType : '',
    project_name: match === 'project' ? projectName : '',
    eventcode: (row && row.eventcode) || '',
    wait_timeout: (row && row.wait_timeout) ?? null,
  }
}

function knockRowKey(row) {
  const match = String((row && row.match) || 'project').trim().toLowerCase() || 'project'
  if (match === 'type') return `type:${String((row && row.device_type) || '').trim()}`
  if (match === 'any') return 'any:*'
  return `project:${String((row && row.project_name) || '').trim()}`
}

async function loadKnockProjectOptions() {
  try {
    const data = await api('/api/dashboard')
    const rows = Array.isArray(data && data.projects) ? data.projects : []
    const seen = new Set()
    const names = []
    for (const row of rows) {
      const name = String((row && row.project_name) || '').trim()
      if (!name || name === '-') continue
      if (seen.has(name)) continue
      seen.add(name)
      names.push(name)
    }
    knockProjectOptions.value = names
  } catch (_) {
    /* 设置页静默：候选项失败不打扰 */
  }
  try {
    if (!productTypes.value.length) await loadProductTypes()
  } catch (_) { /* 静默 */ }
}

function knockTypeOptionsForRow(idx) {
  const rows = Array.isArray(settingsForm.value.knock_projects)
    ? settingsForm.value.knock_projects
    : []
  const taken = new Set()
  rows.forEach((row, i) => {
    if (i === idx) return
    if (String((row && row.match) || '') !== 'type') return
    const code = String((row && row.device_type) || '').trim()
    if (code) taken.add(code)
  })
  const current = String((rows[idx] && rows[idx].device_type) || '').trim()
  const opts = []
  for (const p of enabledProductTypes.value) {
    const code = String((p && p.type_code) || '').trim()
    if (!code) continue
    if (taken.has(code) && code !== current) continue
    const name = String((p && p.display_name) || code).trim()
    opts.push({ value: code, label: `${name} (${code})` })
  }
  return opts
}

function knockProjectSelectOptionsForRow(idx) {
  const rows = Array.isArray(settingsForm.value.knock_projects)
    ? settingsForm.value.knock_projects
    : []
  const taken = new Set()
  rows.forEach((row, i) => {
    if (i === idx) return
    if (String((row && row.match) || 'project') !== 'project') return
    const name = String((row && row.project_name) || '').trim()
    if (name) taken.add(name)
  })
  const current = String((rows[idx] && rows[idx].project_name) || '').trim()
  const opts = []
  for (const name of knockProjectOptions.value) {
    if (taken.has(name) && name !== current) continue
    opts.push({ value: name, label: name })
  }
  return opts
}

function onKnockMatchChange(row) {
  const match = String((row && row.match) || 'project')
  if (match === 'type') {
    row.project_name = ''
  } else if (match === 'project') {
    row.device_type = ''
  } else {
    row.project_name = ''
    row.device_type = ''
  }
}

function knockAddDisabled() {
  const rows = Array.isArray(settingsForm.value.knock_projects)
    ? settingsForm.value.knock_projects
    : []
  const taken = new Set(rows.map((row) => knockRowKey(row)).filter((k) => !k.endsWith(':')))
  const typeFree = enabledProductTypes.value.some((p) => {
    const code = String((p && p.type_code) || '').trim()
    return code && !taken.has(`type:${code}`)
  })
  const projectFree = knockProjectOptions.value.some((name) => !taken.has(`project:${name}`))
  const anyFree = !taken.has('any:*')
  return !typeFree && !projectFree && !anyFree
}

function addKnockProjectRow() {
  if (knockAddDisabled()) return
  if (!Array.isArray(settingsForm.value.knock_projects)) {
    settingsForm.value.knock_projects = []
  }
  settingsForm.value.knock_projects.push({
    match: 'project',
    device_type: '',
    project_name: '',
    eventcode: '',
    wait_timeout: null,
  })
}

function removeKnockProjectRow(idx) {
  if (!Array.isArray(settingsForm.value.knock_projects)) return
  settingsForm.value.knock_projects.splice(idx, 1)
}
async function loadSettings() {
  settings.value = await api('/api/settings')
  syncSettingsForm(settings.value)
}
async function saveSettings() {
  if (settingsSaving.value) return
  const knockRows = Array.isArray(settingsForm.value.knock_projects)
    ? settingsForm.value.knock_projects
    : []
  for (const row of knockRows) {
    const match = String((row && row.match) || 'project')
    if (match === 'type' && !String((row && row.device_type) || '').trim()) {
      ElMessage.warning('请为「设备类型」匹配行选择设备类型')
      return
    }
    if (match === 'project' && !String((row && row.project_name) || '').trim()) {
      ElMessage.warning('请为「工程」匹配行选择工程名')
      return
    }
  }
  const keys = knockRows.map((row) => knockRowKey(row))
  if (new Set(keys).size !== keys.length) {
    ElMessage.warning('Knock 名单存在重复（按匹配方式+键判重）')
    return
  }
  const payload = {
    ...settingsForm.value,
    knock_projects: knockRows.map((row) => {
      const match = String((row && row.match) || 'project')
      const out = { match, eventcode: row.eventcode || '', wait_timeout: row.wait_timeout ?? null }
      if (match === 'type') out.device_type = String(row.device_type || '').trim()
      else if (match === 'project') out.project_name = String(row.project_name || '').trim()
      return out
    }),
  }
  settingsSaving.value = true
  try {
    settings.value = await api('/api/settings', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    syncSettingsForm(settings.value)
    ElMessage.success('系统设置已保存')
  } catch (e) { ElMessage.error(e.message) } finally { settingsSaving.value = false }
}
async function loadProductTypes() { productTypes.value = await api('/api/product-types') }

// ---- v1.2.15：固件基线 ----
const baselines = ref([])
const baselinesLoading = ref(false)
const baselinesRefreshing = ref(false)
const baselineManual = ref({ product_type: '', baseline_tag: '', note: '' })
const baselineManualSaving = ref(false)
const xosBaselines = computed(() =>
  (baselines.value || []).filter((b) => b.scope === 'xos_project')
)
const manualBaselines = computed(() =>
  (baselines.value || []).filter((b) => b.scope === 'product_type')
)
async function loadBaselines() {
  baselinesLoading.value = true
  try {
    const r = await api('/api/firmware/baselines')
    baselines.value = (r && r.baselines) || []
  } catch (e) {
    baselines.value = []
  } finally {
    baselinesLoading.value = false
  }
}
async function refreshBaselines() {
  if (baselinesRefreshing.value) return
  baselinesRefreshing.value = true
  try {
    const r = await api('/api/firmware/baselines/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    })
    const n = (r.updated || []).length
    const u = (r.unmatched_projects || []).length
    const f = (r.failed || []).length
    ElMessage.success(`已刷新 ${n} 个项目（未匹配 ${u}，失败 ${f}）`)
    await loadBaselines()
  } catch (e) {
    ElMessage.error(String(e.message || e))
  } finally {
    baselinesRefreshing.value = false
  }
}
async function saveManualBaseline() {
  const f = baselineManual.value
  if (!f.product_type || !f.baseline_tag) {
    ElMessage.warning('请选择机型并填写标准版本')
    return
  }
  baselineManualSaving.value = true
  try {
    await api('/api/firmware/baselines/manual', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        product_type: f.product_type,
        baseline_tag: f.baseline_tag,
        note: f.note || null,
        enabled: true,
      }),
    })
    ElMessage.success('人工基线已保存')
    await loadBaselines()
  } catch (e) {
    ElMessage.error(String(e.message || e))
  } finally {
    baselineManualSaving.value = false
  }
}
async function disableManualBaseline(row) {
  if (!row) return
  try {
    await api('/api/firmware/baselines/manual', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        product_type: row.scope_key,
        baseline_tag: row.baseline_tag,
        note: row.note || null,
        enabled: false,
      }),
    })
    ElMessage.success('已停用')
    await loadBaselines()
  } catch (e) {
    ElMessage.error(String(e.message || e))
  }
}
async function deleteBaseline(row) {
  if (!row) return
  try {
    await ElMessageBox.confirm('确认删除该基线？', '确认', { type: 'warning' })
  } catch (_) {
    return
  }
  try {
    await api('/api/firmware/baselines/' + row.id, { method: 'DELETE' })
    ElMessage.success('已删除')
    await loadBaselines()
  } catch (e) {
    ElMessage.error(String(e.message || e))
  }
}

// ---- v0.25：编译服务器（SSH 凭据 Fernet 加密，服务端集中执行）----
const buildServers = ref([])
// 当前账号自己的编译服务器（一账号一台）；管理员可在列表看到全部
const myBuildRow = computed(() => buildServers.value.find(b => b.principal_id === (me.value && me.value.principal_id)) || null)
const bsDialog = ref(false)
const bsSaving = ref(false)
const bsRow = ref({ server_id: null, name: '', host: '', port: 22, username: '', auth_mode: 'password', secret: '', work_root: 'tres-auto' })
const bsProbing = ref('')
const bsPubKey = ref('')
const bsPubDialog = ref(false)
async function loadBuildServers() {
  try { buildServers.value = await api('/api/build-servers') } catch (e) { buildServers.value = [] }
}
function openBsCreate() {
  bsRow.value = { server_id: null, name: '', host: '', port: 22, username: '', auth_mode: 'password', secret: '', work_root: 'tres-auto' }
  bsDialog.value = true
}
function openBsEdit(row) {
  bsRow.value = { server_id: row.server_id, name: row.name, host: row.host, port: row.port, username: row.username, auth_mode: row.auth_mode, secret: '', work_root: row.work_root }
  bsDialog.value = true
}
async function saveBs() {
  const r = bsRow.value
  if (!r.name || !r.host || !r.username) { ElMessage.warning('名称/主机/用户名必填'); return }
  bsSaving.value = true
  try {
    const body = { name: r.name, host: r.host, port: r.port, username: r.username, auth_mode: r.auth_mode, work_root: r.work_root }
    if (r.secret) body.secret = r.secret
    let resp = null
    if (r.server_id) {
      resp = await api('/api/build-servers/' + encodeURIComponent(r.server_id), { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    } else {
      resp = await api('/api/build-servers', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    }
    if (resp && resp.dedup_hint) {
      ElMessageBox.confirm(resp.dedup_hint + '。仍要保留这条记录吗？', '疑似重复登记', {
        type: 'warning', confirmButtonText: '保留', cancelButtonText: '去删除',
      }).catch(() => {
        if (resp.server_id) api('/api/build-servers/' + encodeURIComponent(resp.server_id), { method: 'DELETE' }).then(loadBuildServers)
      })
    } else {
      ElMessage.success('已保存')
    }
    bsDialog.value = false
    loadBuildServers()
  } catch (e) { ElMessage.error(e.message) } finally { bsSaving.value = false }
}
async function deleteBs(row) {
  try {
    await ElMessageBox.confirm('确认删除你配置的编译服务器「' + row.name + '」？', '确认', { type: 'warning' })
  } catch (e) { return }
  try {
    await api('/api/build-servers/' + encodeURIComponent(row.server_id), { method: 'DELETE' })
    ElMessage.success('已删除'); loadBuildServers()
  } catch (e) { ElMessage.error(e.message) }
}
async function probeBs(row) {
  bsProbing.value = row.server_id
  try {
    const r = await api('/api/build-servers/' + encodeURIComponent(row.server_id) + '/probe', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) })
    ElMessage.success('探测完成：' + r.status)
    loadBuildServers()
  } catch (e) { ElMessage.error(e.message) } finally { bsProbing.value = '' }
}
function showBsPub(row) { bsPubKey.value = row.public_key || ''; bsPubDialog.value = true }
function bsTagType(status) { return status === 'available' ? 'success' : (status === 'unavailable' ? 'danger' : 'info') }

async function loadContacts() { contacts.value = await api('/api/contacts') }
async function loadSmtp() { smtp.value = await api('/api/settings/smtp') }

async function loadAudit() {
  const q = auditAction.value ? '?action=' + encodeURIComponent(auditAction.value) : ''
  audit.value = await api('/api/audit' + q)
}

async function loadFeedback() {
  if (me.value?.role !== "admin") return
  const q = feedbackStatus.value ? '?status=' + encodeURIComponent(feedbackStatus.value) : ''
  feedbackList.value = await api('/api/feedback' + q)
}

async function reviewFeedback(row, status) {
  let note = ''
  try {
    const r = await ElMessageBox.prompt('可填写评审意见（采纳理由/驳回原因，可留空）', '评审反馈', {
      confirmButtonText: '确定', cancelButtonText: '取消', inputType: 'textarea',
      inputValue: row.admin_note || '',
    })
    note = r.value || ''
  } catch (e) { return }
  try {
    await api('/api/feedback/' + row.feedback_id + '/review', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status, admin_note: note }),
    })
    ElMessage.success('已评审')
    loadFeedback()
  } catch (e) { ElMessage.error(e.message) }
}

async function deleteFeedback(row) {
  try {
    await ElMessageBox.confirm(
      '确认删除这条无效反馈？删除后不可恢复。',
      '删除反馈',
      { confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning' },
    )
  } catch (e) { return }
  try {
    await api('/api/feedback/' + row.feedback_id, { method: 'DELETE' })
    ElMessage.success('已删除')
    loadFeedback()
  } catch (e) { ElMessage.error(e.message) }
}

// ---------------- COMRes（原 WireLog tab，同 key；节点视图 + 资源池） ----------------
const wlNodes = ref([])
const wlDetail = ref(null)
const diagNode = ref(null)
const wlDetailId = ref(null)
const wlNodesError = ref('')
const wlDetailError = ref('')
const wlConfigForm = ref({
  heartbeat_interval_s: 60,
  log_level: 'info',
  keepalive_enabled: true,
  keepalive_interval_s: 60,
  consistency_interval_s: 600,
})
// /api/comres/resources → { allocated, bound, pool, inactive }
const comresAllocated = ref([])
const comresBound = ref([])
const comresPool = ref([])
const comresInactive = ref([])
const comresReachSummary = ref({ total: 0, ok: 0, fail: 0 })
const comresError = ref('')
const comresLoading = ref(false)
const comresReachBusy = ref(false)
const comresShowInactiveOnly = ref(false)
const comresPruneBusy = ref(false)
// 1.2.18：最近一次真实 prune 摘要（后台 60s 自动跑，摘要覆盖写 Setting）
const comresPruneLast = ref(null)

// 设备资源包（v0.42）：ADB + 串口成套
const bundleData = ref(null)      // { devices, unattached_serial, summary }
const bundleError = ref('')
const bundleLoading = ref(false)
const bundleOnlySerial = ref(true)  // 默认只显示有串口的设备

// 串口恢复
const recoverDialog = ref(false)
const recoverDevice = ref(null)
const recoverChannel = ref(null)
const recoverLevel = ref('readonly')
const recoverBusy = ref(false)
const recoverResult = ref(null)

// t981：设备指纹抽屉
const fpDrawer = ref(false)
const fpDrawerTitle = ref('设备指纹')
const fpDrawerData = ref(null) // { fingerprint, fp_verdict, node_id, slot, com }
const fpDrawerLoading = ref(false)

// COMRes 授权抽屉（客户端自助申请审批）
const comresAuthDrawer = ref(false)
const comresAuthLoading = ref(false)
const comresAuthError = ref('')
const comresAuthItems = ref([])
const comresAuthPendingCount = ref(0)
const comresAuthLastApprovedAt = ref(null)
const comresAutoApprove = ref(true)
const comresAuthFilter = ref('all') // all | pending | approved | rejected | revoked
const comresAuthBusyId = ref(null)

// 客户端版本策略（P1，0.54.31）
const versionPolicy = ref(null)      // 后端返回的策略对象（含 default/platforms/nodes）
const versionPolicyLoading = ref(false)
const versionPolicyBusy = ref(false)
const versionPolicyForm = reactive({
  min_version: '',
  enforce: false,
  channel: 'prod',
  message: '',
})

// 客户端安装包（t976）
const packages = ref([])
const packagesLoading = ref(false)
const packagesError = ref('')
const packageUploadBusy = ref(false)
const packageForm = reactive({
  name: 'elsb',
  version: '',
  platform: 'Windows',
  channel: 'prod',
  notes: '',
  file: null,
})

// Both resource views use the same permission-filtered virtual wiring snapshot.
const virtualBindings = ref(null)
const virtualUnknown = computed(() => virtualBindings.value === null)
const serialTarget = computed(() => virtualSerialTargets(virtualBindings.value || []))
const prVirtualTarget = computed(() => virtualPowerTargets(virtualBindings.value || []))
let bindingChecked = 0
let bindingRequest
watch(me, () => {
  virtualBindings.value = null
  bindingChecked = 0
  bindingRequest = null
}, { flush: 'sync' })
function refreshVirtualBindings(force = false) {
  if (bindingRequest) return bindingRequest
  if (!force && Date.now() - bindingChecked < 15000) return
  const user = me.value
  const request = api('/api/debug/resources').then(data => {
    if (me.value === user) virtualBindings.value = Array.isArray(data?.bound_resources) ? data.bound_resources : null
  }).catch(() => {
    if (me.value === user) virtualBindings.value = null
  }).finally(() => {
    if (bindingRequest === request) {
      bindingChecked = Date.now()
      bindingRequest = null
    }
  })
  bindingRequest = request
  return request
}

const comresAllRows = computed(() => {
  const inactive = comresInactive.value || []
  if (comresShowInactiveOnly.value) {
    return inactive
  }
  return [
    ...(comresAllocated.value || []),
    ...(comresBound.value || []),
    ...(comresPool.value || []),
    ...inactive,
  ]
})
/** 设备中心顶部：串口资源 / 在池端口（来自 /api/comres/resources） */
const comresPortStats = computed(() => {
  const allocated = (comresAllocated.value || []).length
  const { bound, pool } = serialPoolCounts(comresBound.value, comresPool.value, serialTarget.value)
  const inactive = (comresInactive.value || []).length
  return {
    total: allocated + bound + pool + inactive,
    allocated,
    bound: virtualUnknown.value ? '—' : bound,
    pool: virtualUnknown.value ? '—' : pool,
    inactive,
  }
})

const comresByNode = computed(() => {
  const m = Object.create(null)
  for (const r of comresAllRows.value) {
    const id = r && r.node_id
    if (!id) continue
    if (!m[id]) m[id] = []
    m[id].push(r)
  }
  return m
})

function wlNodeSerialRows(nodeId) {
  return (comresByNode.value && comresByNode.value[nodeId]) || []
}
function wlNodeHasSerial(nodeId) {
  return wlNodeSerialRows(nodeId).length > 0
}
function wlOnlinePortCount(nodeId) {
  return wlNodeSerialRows(nodeId).filter(
    (r) => r && (r.health_state === 'online' || r.health_state === 'ready'),
  ).length
}
/** 1.2.4：优先 client_app_version，缺失回退 sw_version */
function wlClientVersion(row) {
  if (!row) return '—'
  const v = row.display_client_version || row.client_app_version || row.sw_version
  return (v != null && String(v).trim()) ? String(v).trim() : '—'
}
function wlNodeAuthStatus(row) {
  return (row && row.auth_status) || 'none'
}
function wlNodeAuthSource(row) {
  return (row && row.auth_source) || 'none'
}
function wlAuthSourceLabel(source) {
  if (source === 'token') return '预置 token'
  if (source === 'apply') return '自助申请'
  return ''
}
function wlNodeAuthorized(row) {
  const st = wlNodeAuthStatus(row)
  // 已批准；存量无申请记录（none）仍视为可用（与池口径一致）
  return st === 'approved' || st === 'none'
}
function wlAuthBadge(status) {
  const map = {
    approved: { label: '已授权', type: 'success' },
    pending: { label: '待审批', type: 'warning' },
    rejected: { label: '已拒绝', type: 'danger' },
    revoked: { label: '已撤销', type: 'info' },
    none: { label: '未申请', type: 'info' },
  }
  return map[status] || map.none
}
function wlNodeRowClass({ row }) {
  const parts = []
  if (!wlNodeHasSerial(row.node_id)) parts.push('comres-no-serial')
  if (!wlNodeAuthorized(row)) parts.push('comres-unauthorized')
  return parts.join(' ')
}

/** 端口/资源行是否具备可展示的串口信息（无则灰显，禁止打开） */
function portHasSerial(row) {
  if (!row) return false
  return !!(row.endpoint || row.com || row.com_name || row.tty
    || row.com_key || row.shell_reachable || row.tcp_port)
}
/** TCP COM 主键：以槽位/端口号命名，不从 tty 名出发 */
function portTcpComLabel(row) {
  if (!row) return '—'
  if (row.slot != null) return 'TCP COM ' + row.slot
  if (row.tcp_port != null) return 'TCP COM ' + row.tcp_port
  return 'TCP COM'
}
function portTcpHost(row) {
  if (!row) return ''
  if (row.node_ip) return row.node_ip
  const ep = row.endpoint || ''
  const m = ep.match(/^tcp:\/\/([^:]+)/i)
  return m ? m[1] : ''
}
function portTcpPortNum(row) {
  if (!row) return null
  if (row.tcp_port != null) return row.tcp_port
  const ep = row.endpoint || ''
  const m = ep.match(/^tcp:\/\/[^:]+:(\d+)/i)
  return m ? Number(m[1]) : null
}
function portEndpointText(row) {
  const host = portTcpHost(row)
  const port = portTcpPortNum(row)
  if (host && port != null) return 'tcp://' + host + ':' + port
  return (row && (row.endpoint || row.com_key)) || '—'
}
/** 来源节点名：资源行里优先查节点台账，其次用当前详情 */
function comresNodeById(nodeId) {
  const list = (wlNodes && wlNodes.value) || []
  const hit = list.find((n) => n && n.node_id === nodeId)
  if (hit) return hit
  if (wlDetail.value && wlDetail.value.node_id === nodeId) return wlDetail.value
  return null
}
function portSourceName(row) {
  if (!row) return '—'
  const n = comresNodeById(row.node_id)
  return (n && (n.display_name || n.node_id)) || row.node_id || '—'
}
/** 浏览器可直接打开的串口控制台（serialhub 自带前端） */
function portConsoleUrl(row) {
  const host = portTcpHost(row)
  if (!host) return ''
  const hp = (row && row.node_http_port) || 8787
  return 'http://' + host + ':' + hp + '/'
}

/** 节点列表「接入地址」列：advertise_host|ip + :http_port */
function wlNodeAccessHost(row) {
  if (!row) return ''
  return (row.advertise_host || row.ip || '').toString().trim()
}
function wlNodeAccessPort(row) {
  if (!row) return 8780
  const p = row.http_port
  if (p == null || p === '') return 8780
  const n = Number(p)
  return Number.isFinite(n) ? n : 8780
}
function wlNodeAccessText(row) {
  const host = wlNodeAccessHost(row)
  if (!host) return '—'
  return host + ':' + wlNodeAccessPort(row)
}
/** 兼容旧名 */
function wlNodeLocationHost(row) { return wlNodeAccessHost(row) }
function wlNodeLocationPort(row) { return wlNodeAccessPort(row) }
function wlNodeLocationText(row) { return wlNodeAccessText(row) }

/** 登记位置字符串（列表 top-level location；详情 location.location；无则 ''） */
function wlNodeRegisteredLocation(row) {
  if (!row) return ''
  const top = row.location
  if (typeof top === 'string') return top.trim()
  if (top && typeof top === 'object' && top.location != null) {
    const s = String(top.location).trim()
    if (s) return s
  }
  if (row.config && row.config.location != null) {
    const s = String(row.config.location).trim()
    if (s) return s
  }
  return ''
}
function wlNodeRegisteredLocationText(row) {
  return wlNodeRegisteredLocation(row) || '—'
}
/** 资源行：优先行内 location，否则从来源节点查 */
function wlResourceLocationText(row) {
  if (row && row.location != null && String(row.location).trim()) {
    return String(row.location).trim()
  }
  const nid = row && row.node_id
  if (!nid) return '—'
  const node = ((wlNodes && wlNodes.value) || []).find((n) => n && n.node_id === nid)
  return wlNodeRegisteredLocationText(node)
}
/** 优先 API console_url_effective；否则用 portConsoleUrl 兜底 */
function wlNodeConsoleUrlEffective(row) {
  if (!row) return ''
  const loc = row.location
  const fromApi = (row.console_url_effective
    || (loc && typeof loc === 'object' && loc.console_url_effective)
    || row.console_url
    || (loc && typeof loc === 'object' && loc.console_url)
    || '').toString().trim()
  if (fromApi) return fromApi
  const host = wlNodeAccessHost(row)
  if (!host) return ''
  return 'http://' + host + ':' + wlNodeAccessPort(row) + '/'
}
function wlDetailLocation() {
  const loc = wlDetail.value && wlDetail.value.location
  return (loc && typeof loc === 'object') ? loc : {}
}
function wlDetailLocVal(key) {
  const loc = wlDetailLocation()
  const v = loc[key]
  if (v == null || v === '') return null
  return v
}
function openWlNodeConsole(row) {
  const url = wlNodeConsoleUrlEffective(row)
  if (!url) {
    ElMessage.warning('无可打开的控制台地址')
    return
  }
  window.open(url, '_blank')
}
function copyWlConsoleUrl() {
  const url = wlNodeConsoleUrlEffective(wlDetail.value)
  if (!url) return
  copyText(url, '已拷贝控制台地址')
}
async function openPortConsole(row) {
  const nodeId = (row && row.node_id) || wlDetailId.value
  if (!nodeId) {
    // 没有 node_id 时退回旧的裸地址（至少能打开，token 需手工填）
    const url = portConsoleUrl(row)
    if (!url) { ElMessage.warning('该端口未上报节点地址，无法打开控制台'); return }
    window.open(url, '_blank')
    return
  }
  // 先开空白页，避免 await 之后被浏览器当弹窗拦截
  const win = window.open('about:blank', '_blank')
  try {
    const q = new URLSearchParams({ node_id: nodeId })
    if (row && row.slot != null) q.set('slot', row.slot)
    const r = await api('/api/comres/console-url?' + q.toString())
    if (!r || !r.url) throw new Error('节点未返回控制台地址')
    win.location.href = r.url
  } catch (e) {
    if (win) win.close()
    ElMessage.error('打开控制台失败：' + String(e.message || e))
  }
}
function copyPortEndpoint(row) {
  const text = portEndpointText(row)
  if (!text || text === '—') return
  copyText(text, '已拷贝接入地址')
}
function gotoPortSource(row) {
  if (!row || !row.node_id) return
  if (wlDetailId.value === row.node_id) return
  openWlDetail(row.node_id)
}

/** 已绑定/可用：可打开浏览器 TCP shell */
function portCanOpen(row) {
  if (!portHasSerial(row)) return false
  if (row.shell_reachable) return true
  if (row.endpoint && row.slot != null) return true
  const hs = row.health_state
  return !!(row.endpoint && (hs === 'online' || hs === 'ready' || !hs || hs === 'unknown'))
}
function findComresForPort(port) {
  const nodeId = wlDetailId.value || (wlDetail.value && wlDetail.value.node_id)
  if (!nodeId || !port) return null
  const rows = wlNodeSerialRows(nodeId)
  return rows.find((r) =>
    (port.slot != null && r.slot === port.slot)
    || (port.endpoint && r.endpoint === port.endpoint)
    || (port.com_name && r.com === port.com_name),
  ) || null
}
function portAllocated(row) {
  const meta = findComresForPort(row)
  if (meta) return !!meta.allocated
  return !!row.allocated
}
function portAllocatedBy(row) {
  const meta = findComresForPort(row)
  if (meta && meta.allocated) return meta.allocated_by || ''
  return row.allocated_by || ''
}
function portOccupancyLabel(row) {
  const meta = findComresForPort(row) || row
  if (meta && meta.allocated) {
    const by = meta.allocated_by || '—'
    const exp = meta.allocated_expire ? formatLocal(meta.allocated_expire) : '—'
    return '占用：' + by + ' · 到期 ' + exp
  }
  if (serialTarget.value(row, wlDetailId.value) || meta?.state === 'bound') return '已绑定未分配'
  return virtualUnknown.value ? '虚拟绑定待核实' : '资源池'
}
function portSn(row) {
  if (row.sn) return row.sn
  if (row.bound_device && row.bound_device.sn) return row.bound_device.sn
  return ''
}
function portMac(row) {
  if (row.mac) return row.mac
  if (row.shell_mac) return row.shell_mac
  if (row.bound_device && row.bound_device.mac) return row.bound_device.mac
  return ''
}
function comresOccupancyLabel(row) {
  if (row && row.allocated) {
    const by = row.allocated_by || '—'
    const exp = row.allocated_expire ? formatLocal(row.allocated_expire) : '—'
    return '占用：' + by + ' · 到期 ' + exp
  }
  if (serialTarget.value(row) || row?.state === 'bound') return '已绑定未分配'
  return virtualUnknown.value ? '虚拟绑定待核实' : '资源池'
}
function comresRowClass({ row }) {
  const parts = []
  if (!portHasSerial(row)) parts.push('comres-no-serial')
  if (row && (row.inactive || row.state === 'stale' || row.state === 'superseded'
      || row.state === 'offline' || row.health_state === 'stale'
      || row.health_state === 'superseded')) {
    parts.push('comres-inactive')
  }
  if (row && row.auth_status && row.auth_status !== 'approved' && row.auth_status !== 'none') {
    parts.push('comres-unauthorized')
  }
  return parts.join(' ')
}

function comresInactiveLabel(row) {
  if (!row) return ''
  const reason = row.inactive_reason || row.state || row.health_state || ''
  const map = {
    endpoint_superseded: '端点被取代',
    heartbeat_stale: '心跳超时',
    port_offline: '端口离线',
    node_dormant: '节点休眠',
    stale: '失效',
    superseded: '已取代',
    offline: '离线',
  }
  return map[reason] || reason || '失效'
}

/** 可达列展示：未测 / 可连 / 无路由|拒连|超时|错误码 */
function comresReachLabel(row) {
  if (!row || row.reach_ok == null || row.reach_checked_at == null) {
    return { text: '未测', ok: null, tip: '尚未做 TRES→endpoint 探测' }
  }
  const checked = (row.endpoint || '') + ' · 探测时间 ' + formatLocal(row.reach_checked_at)
  if (row.health_state === 'stale') {
    const last = row.reach_ok ? '可连' : '不可达'
    return { text: '已过期（上次' + last + '）', ok: null, tip: checked + ' · 等待节点重新上报' }
  }
  if (row.reach_ok === true) {
    return { text: '✓ 可连', ok: true, tip: checked }
  }
  const err = row.reach_error || 'error'
  const map = {
    no_route: '✗ 无路由',
    refused: '✗ 拒连',
    timeout: '✗ 超时',
    dns: '✗ DNS',
  }
  const text = map[err] || ('✗ ' + err)
  const tip = checked + ' · ' + err
  return { text, ok: false, tip }
}

function portHasFingerprint(row) {
  return !!(row && row.fingerprint && typeof row.fingerprint === 'object')
}

function fpVerdictMeta(verdict) {
  const v = (verdict || '').toLowerCase()
  if (v === 'ok') return { text: 'ok', type: 'success' }
  if (v === 'partial') return { text: 'partial', type: 'warning' }
  if (v === 'failed') return { text: 'failed', type: 'danger' }
  return { text: verdict || '—', type: 'info' }
}

function fpPrimaryIface(fp) {
  if (!fp || typeof fp !== 'object') return null
  const ident = fp.identity || {}
  return ident.mac_iface || ident.ip_iface || null
}

function fpNetRows(fp) {
  if (!fp || !Array.isArray(fp.net)) return []
  const primary = fpPrimaryIface(fp)
  return fp.net.map((n) => ({
    ...n,
    primary: !!(primary && n && n.iface === primary),
  }))
}

async function openFingerprintDrawer(row) {
  if (!row) return
  const nodeId = row.node_id
  const slot = row.slot
  const titleBits = [
    slot != null ? 'TCP COM ' + slot : (row.com || row.com_name || ''),
    row.node_id,
  ].filter(Boolean)
  fpDrawerTitle.value = '设备指纹 · ' + titleBits.join(' · ')
  fpDrawerData.value = {
    node_id: nodeId,
    slot,
    com: row.com || row.com_name,
    fingerprint: row.fingerprint || null,
    fp_verdict: row.fp_verdict || (row.fingerprint && row.fingerprint.verdict) || null,
  }
  fpDrawer.value = true
  // 有 node/slot 时再拉一次单查，保证原样 JSON
  if (nodeId != null && slot != null && !portHasFingerprint(row)) {
    return
  }
  if (nodeId == null || slot == null) return
  fpDrawerLoading.value = true
  try {
    const r = await api(`/api/comres/ports/${encodeURIComponent(nodeId)}/${encodeURIComponent(slot)}/fingerprint`)
    if (r && r.fingerprint) {
      fpDrawerData.value = {
        ...fpDrawerData.value,
        fingerprint: r.fingerprint,
        fp_verdict: r.fp_verdict || (r.fingerprint && r.fingerprint.verdict) || null,
      }
    }
  } catch (e) {
    // 抽屉已用行内数据，单查失败不阻断
  } finally {
    fpDrawerLoading.value = false
  }
}

function isAuthExpired(e) {
  return !!(e && e.status === 401)
}

async function loadComresResources(retry = 2) {
  comresLoading.value = true
  comresError.value = ''
  try {
    const [r] = await Promise.all([api('/api/comres/resources'), refreshVirtualBindings(true)])
    comresAllocated.value = Array.isArray(r && r.allocated) ? r.allocated : []
    comresBound.value = Array.isArray(r && r.bound) ? r.bound : []
    comresPool.value = Array.isArray(r && r.pool) ? r.pool : []
    comresInactive.value = Array.isArray(r && r.inactive) ? r.inactive : []
    const rs = (r && r.reach_summary) || {}
    comresReachSummary.value = {
      total: Number(rs.total) || 0,
      ok: Number(rs.ok) || 0,
      fail: Number(rs.fail) || 0,
    }
  } catch (e) {
    // 会话失效：api() 已把 me 置空并切回登录页，这里静默清空、不弹「加载失败：未登录」
    if (isAuthExpired(e)) {
      comresAllocated.value = []
      comresBound.value = []
      comresPool.value = []
      comresInactive.value = []
      comresReachSummary.value = { total: 0, ok: 0, fail: 0 }
      comresError.value = ''
      return
    }
    // 首屏偶发失败（会话/服务刚重启）不要留下"串口资源 0"的假象：退避重试一次
    if (retry > 0) {
      comresLoading.value = false
      setTimeout(() => loadComresResources(retry - 1), 1500)
      return
    }
    comresAllocated.value = []
    comresBound.value = []
    comresPool.value = []
    comresInactive.value = []
    comresReachSummary.value = { total: 0, ok: 0, fail: 0 }
    comresError.value = String(e.message || e)
    ElMessage.error('COMRes 资源加载失败：' + comresError.value)
  } finally {
    comresLoading.value = false
  }
}

async function loadComresBundles() {
  bundleLoading.value = true
  bundleError.value = ''
  try {
    bundleData.value = await api('/api/comres/bundles')
  } catch (e) {
    bundleData.value = null
    if (isAuthExpired(e)) { bundleError.value = ''; return }
    bundleError.value = String(e.message || e)
    ElMessage.error('设备资源包加载失败：' + bundleError.value)
  } finally {
    bundleLoading.value = false
  }
}

const bundleRows = computed(() => {
  const rows = (bundleData.value && bundleData.value.devices) || []
  const list = bundleOnlySerial.value ? rows.filter((x) => x.channels.serial.length) : rows
  return [...list].sort((a, b) => {
    const d = (b.channels.serial.length ? 1 : 0) - (a.channels.serial.length ? 1 : 0)
    if (d) return d
    return (a.identity.display_name || a.device_id).localeCompare(b.identity.display_name || b.device_id, 'zh')
  })
})

function bundleSerialEndpoint(ch) {
  return ch.endpoint || (ch.tcp_port ? `tcp://<节点IP>:${ch.tcp_port}` : '—')
}

function openRecover(device, ch) {
  recoverDevice.value = device
  recoverChannel.value = ch
  recoverLevel.value = 'readonly'
  recoverResult.value = null
  recoverDialog.value = true
}

async function runRecover() {
  if (!recoverDevice.value || !recoverChannel.value) return
  if (recoverLevel.value !== 'readonly') {
    try {
      await ElMessageBox.confirm(
        recoverLevel.value === 'reboot'
          ? '确定要整机重启？设备会断开数十秒。'
          : '确定重启 adbd？ADB 会短暂中断。',
        '串口恢复确认', { type: 'warning', confirmButtonText: '执行', cancelButtonText: '取消' },
      )
    } catch (e) { return }
  }
  recoverBusy.value = true
  recoverResult.value = null
  try {
    recoverResult.value = await api('/api/comres/recover', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        device_id: recoverDevice.value.device_id,
        level: recoverLevel.value,
        slot: recoverChannel.value.source.slot,
      }),
    })
    ElMessage.success(recoverResult.value.ok ? '串口恢复完成' : '已下发，但未确认完成，请看输出')
  } catch (e) {
    ElMessage.error('串口恢复失败：' + String(e.message || e))
  } finally {
    recoverBusy.value = false
  }
}

async function runComresReachability() {
  comresReachBusy.value = true
  try {
    const r = await api('/api/comres/reachability', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
    const failN = Array.isArray(r && r.failed) ? r.failed.length : 0
    ElMessage.success(
      `可达探测完成：检查 ${r && r.checked != null ? r.checked : 0}，`
      + `成功 ${r && r.ok != null ? r.ok : 0}，失败 ${failN}`,
    )
    await loadComresResources()
  } catch (e) {
    ElMessage.error('可达探测失败：' + String(e.message || e))
  } finally {
    comresReachBusy.value = false
  }
}

function formatBytes(n) {
  const v = Number(n) || 0
  if (v < 1024) return v + ' B'
  if (v < 1024 * 1024) return (v / 1024).toFixed(1) + ' KB'
  return (v / (1024 * 1024)).toFixed(2) + ' MB'
}

function sha12(s) {
  return (s || '').slice(0, 12)
}

async function loadPackages() {
  packagesLoading.value = true
  packagesError.value = ''
  try {
    const r = await api('/api/packages')
    packages.value = Array.isArray(r && r.items) ? r.items : []
  } catch (e) {
    packages.value = []
    packagesError.value = String(e.message || e)
    ElMessage.error('安装包列表加载失败：' + packagesError.value)
  } finally {
    packagesLoading.value = false
  }
}

function onPackageFileChange(uploadFile) {
  packageForm.file = uploadFile && uploadFile.raw ? uploadFile.raw : null
  if (packageForm.file && !packageForm.version) {
    const m = String(packageForm.file.name || '').match(/(\d+\.\d+\.\d+)/)
    if (m) packageForm.version = m[1]
  }
}

async function uploadPackage() {
  if (!packageForm.file) {
    ElMessage.warning('请先选择安装包文件')
    return
  }
  if (!packageForm.version || !packageForm.name) {
    ElMessage.warning('请填写名称与版本号')
    return
  }
  packageUploadBusy.value = true
  try {
    const fd = new FormData()
    fd.append('file', packageForm.file)
    fd.append('name', packageForm.name)
    fd.append('version', packageForm.version)
    fd.append('platform', packageForm.platform)
    fd.append('channel', packageForm.channel)
    if (packageForm.notes) fd.append('notes', packageForm.notes)
    await api('/api/packages', { method: 'POST', body: fd })
    ElMessage.success('上传成功')
    packageForm.version = ''
    packageForm.notes = ''
    packageForm.file = null
    await loadPackages()
  } catch (e) {
    ElMessage.error('上传失败：' + String(e.message || e))
  } finally {
    packageUploadBusy.value = false
  }
}

async function deletePackage(row) {
  try {
    await ElMessageBox.confirm(
      `删除安装包 ${row.name} ${row.version}（${row.platform}）？`,
      '确认删除',
      { type: 'warning' },
    )
  } catch (e) { return }
  try {
    await api('/api/packages/' + row.id, { method: 'DELETE' })
    ElMessage.success('已删除')
    await loadPackages()
  } catch (e) {
    ElMessage.error('删除失败：' + String(e.message || e))
  }
}

function packageDownloadHref(row) {
  return apiUrl(row.download_url || ('/api/packages/' + row.id + '/download'))
}

function switchComresTab(key) {
  if (comresTab.value === key) return
  comresTab.value = key
  if (key === 'nodes') {
    loadWlNodes()
    loadComresResources()
  } else if (key === 'pool') {
    loadComresResources()
  } else if (key === 'bundles') {
    loadComresBundles()
  }
}

async function copySha256(row) {
  try {
    await navigator.clipboard.writeText(row.sha256 || '')
    ElMessage.success('已复制完整 sha256')
  } catch (e) {
    ElMessage.error('复制失败')
  }
}

async function loadComresPruneStatus() {
  try {
    const r = await api('/api/comres/maintenance/last')
    comresPruneLast.value = r || null
  } catch (e) {
    comresPruneLast.value = null
  }
}

function comresPruneLastText() {
  const box = comresPruneLast.value
  const last = box && box.last
  if (!last) {
    const iv = box && box.interval_s ? box.interval_s : 60
    return '暂无清理记录：后台每 ' + iv + ' 秒自动清理一次，清到东西时才会留痕'
  }
  const who = last.trigger === 'auto' ? '自动' : '手动'
  const parts = [
    '上次清理 ' + formatLocal(last.at) + '（' + who + (last.actor ? '：' + last.actor : '') + '）',
    '处理 ' + (last.applied_count || 0) + ' 项',
    '重复 ' + (last.duplicates || 0),
    '失效 ' + (last.stale || 0),
    '孤儿 ' + (last.orphan_nodes || 0),
    '僵尸占用 ' + (last.allocated_zombie || 0),
  ]
  return parts.join(' · ')
}

async function runComresPrune() {
  comresPruneBusy.value = true
  try {
    const audit = await api('/api/comres/maintenance/audit')
    const c = (audit && audit.counts) || {}
    const lines = [
      `重复组：${c.duplicates || 0}`,
      `心跳超时节点：${c.stale || 0}（约 ${c.stale_ports || 0} 端口）`,
      `孤儿/残留节点：${c.orphan_nodes || 0}（约 ${c.orphan_ports || 0} 端口）`,
      `幽灵占用：${c.allocated_zombie || 0}`,
    ]
    const samples = []
    for (const d of (audit.duplicates || []).slice(0, 2)) {
      samples.push(`· 重复 ${d.kind} ${d.com || d.com_key || ''} ×${d.count}`)
    }
    for (const s of (audit.stale || []).slice(0, 2)) {
      samples.push(`· stale ${s.node_id} (${s.display_name || ''})`)
    }
    for (const o of (audit.orphan_nodes || []).slice(0, 2)) {
      samples.push(`· orphan ${o.node_id} → ${o.action}`)
    }
    const body = lines.join('\n')
      + (samples.length ? '\n\n样例：\n' + samples.join('\n') : '')
      + '\n\n确认后将按规则执行 prune（写审计）。'
    await ElMessageBox.confirm(body, '清理无效资源（审计预览）', {
      type: 'warning',
      confirmButtonText: '执行清理',
      cancelButtonText: '取消',
      customClass: 'wl-enroll-box',
    })
    const r = await api('/api/comres/maintenance/prune', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ dry_run: false }),
    })
    ElMessage.success('清理完成：处理 ' + (r.applied_count || 0) + ' 项')
    loadWlNodes()
    loadComresPruneStatus()
  } catch (e) {
    if (e === 'cancel' || e?.message === 'cancel') return
    ElMessage.error(String(e.message || e))
  } finally {
    comresPruneBusy.value = false
  }
}

function copyNodeToken() {
  const t = wlDetail.value && wlDetail.value.node_token
  if (!t) {
    ElMessage.warning('无可用 token（历史节点可能未存密文，请让客户端重新申请）')
    return
  }
  copyText(t, '已拷贝 node_token')
}

async function loadComresAuthSummary() {
  try {
    const r = await api('/api/comres/applications?page=1&page_size=1')
    comresAuthPendingCount.value = Number(r && r.pending_count) || 0
    comresAuthLastApprovedAt.value = (r && r.last_approved_at) || null
    if (typeof r.auto_approve === 'boolean') comresAutoApprove.value = r.auto_approve
  } catch (_) {
    /* 概览失败不阻断主视图 */
  }
}

async function loadComresApplications() {
  comresAuthLoading.value = true
  comresAuthError.value = ''
  try {
    const q = new URLSearchParams({ page: '1', page_size: '100' })
    if (comresAuthFilter.value && comresAuthFilter.value !== 'all') {
      q.set('status', comresAuthFilter.value)
    }
    const r = await api('/api/comres/applications?' + q.toString())
    comresAuthItems.value = Array.isArray(r && r.items) ? r.items : []
    comresAuthPendingCount.value = Number(r && r.pending_count) || 0
    comresAuthLastApprovedAt.value = (r && r.last_approved_at) || null
    if (typeof r.auto_approve === 'boolean') comresAutoApprove.value = r.auto_approve
  } catch (e) {
    comresAuthItems.value = []
    comresAuthError.value = String(e.message || e)
  } finally {
    comresAuthLoading.value = false
  }
}

function openComresAuthDrawer() {
  comresAuthDrawer.value = true
  loadComresApplications()
}

async function toggleComresAutoApprove(val) {
  try {
    const r = await api('/api/comres/apply-settings', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ auto_approve: !!val }),
    })
    comresAutoApprove.value = !!(r && r.auto_approve)
    ElMessage.success(comresAutoApprove.value ? '已开启自动批准' : '已关闭自动批准（需人工审批）')
  } catch (e) {
    comresAutoApprove.value = !val
    ElMessage.error(String(e.message || e))
  }
}

async function loadVersionPolicy() {
  versionPolicyLoading.value = true
  try {
    const r = await api('/api/comres/version-policy')
    const p = r && r.policy
    versionPolicy.value = (p && typeof p === 'object') ? p : {}
    const d = p && p.default
    if (d && typeof d === 'object') {
      versionPolicyForm.min_version = d.min_version || ''
      versionPolicyForm.enforce = !!d.enforce
      versionPolicyForm.channel = d.channel || 'prod'
      versionPolicyForm.message = d.message || ''
    }
  } catch (e) {
    versionPolicy.value = null
    versionPolicyLoading.value = false
    return
  }
  versionPolicyLoading.value = false
}

async function saveVersionPolicy() {
  const mv = String(versionPolicyForm.min_version || '').trim()
  if (!mv) {
    ElMessage.warning('min_version 不能为空')
    return
  }
  versionPolicyBusy.value = true
  try {
    const body = {
      default: {
        min_version: mv,
        enforce: !!versionPolicyForm.enforce,
        channel: versionPolicyForm.channel || 'prod',
      },
    }
    if (String(versionPolicyForm.message || '').trim()) {
      body.default.message = String(versionPolicyForm.message).trim()
    }
    const r = await api('/api/comres/version-policy', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    versionPolicy.value = (r && r.policy) ? r.policy : body
    ElMessage.success('已保存客户端版本策略')
  } catch (e) {
    ElMessage.error(String(e.message || e))
  } finally {
    versionPolicyBusy.value = false
  }
}

async function clearVersionPolicy() {
  versionPolicyBusy.value = true
  try {
    await api('/api/comres/version-policy', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
    versionPolicy.value = {}
    versionPolicyForm.min_version = ''
    versionPolicyForm.enforce = false
    versionPolicyForm.channel = 'prod'
    versionPolicyForm.message = ''
    ElMessage.success('已清空版本策略（恢复不限制）')
  } catch (e) {
    ElMessage.error(String(e.message || e))
  } finally {
    versionPolicyBusy.value = false
  }
}

async function comresApprove(row) {
  comresAuthBusyId.value = row.request_id
  try {
    await api('/api/comres/applications/' + row.request_id + '/approve', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
    ElMessage.success('已批准')
    await loadComresApplications()
    loadWlNodes()
  } catch (e) {
    ElMessage.error(String(e.message || e))
  } finally {
    comresAuthBusyId.value = null
  }
}

async function comresReject(row) {
  try {
    const { value } = await ElMessageBox.prompt('请填写拒绝原因', '拒绝申请', {
      confirmButtonText: '拒绝',
      cancelButtonText: '取消',
      inputPattern: /\S+/,
      inputErrorMessage: '原因不能为空',
    })
    comresAuthBusyId.value = row.request_id
    await api('/api/comres/applications/' + row.request_id + '/reject', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: value }),
    })
    ElMessage.success('已拒绝')
    await loadComresApplications()
    loadWlNodes()
  } catch (e) {
    if (e === 'cancel' || e?.message === 'cancel') return
    ElMessage.error(String(e.message || e))
  } finally {
    comresAuthBusyId.value = null
  }
}

async function comresRevoke(row) {
  try {
    await ElMessageBox.confirm(
      `撤销「${row.display_name || row.client_id}」的授权？节点将退役并从资源池下架。`,
      '撤销授权', { type: 'warning' })
    comresAuthBusyId.value = row.request_id
    await api('/api/comres/applications/' + row.request_id + '/revoke', { method: 'POST' })
    ElMessage.success('已撤销')
    await loadComresApplications()
    loadWlNodes()
  } catch (e) {
    if (e === 'cancel' || e?.message === 'cancel') return
    ElMessage.error(String(e.message || e))
  } finally {
    comresAuthBusyId.value = null
  }
}

function shortClientId(id) {
  if (!id) return '—'
  return String(id).slice(0, 8)
}

async function loadWlNodes() {
  wlNodesError.value = ''
  try {
    wlNodes.value = await api('/api/wirelog/nodes')
  } catch (e) {
    wlNodes.value = []
    wlNodesError.value = isAuthExpired(e) ? '' : String(e.message || e)
    if (!isAuthExpired(e)) ElMessage.error('节点列表加载失败：' + wlNodesError.value)
  }
  loadComresResources()
  loadComresAuthSummary()
  if (wlDetailId.value) openWlDetail(wlDetailId.value)
}

async function openWlDetail(nodeId) {
  wlDetailError.value = ''
  try {
    wlDetail.value = await api('/api/wirelog/nodes/' + nodeId)
    wlDetailId.value = nodeId
    diagNode.value = null
    if (me.value?.role === 'admin' && !me.value.assist_id) {
      api('/api/diagnostics/nodes/' + encodeURIComponent(nodeId)).then(data => {
        if (wlDetailId.value === nodeId) diagNode.value = data
      }).catch(() => {})
    }
    wlConfigForm.value = { ...wlConfigForm.value, ...(wlDetail.value.config || {}) }
  } catch (e) {
    wlDetailError.value = String(e.message || e)
    ElMessage.error('节点详情加载失败：' + wlDetailError.value)
  }
}

function closeWlDetail() { wlDetail.value = null; wlDetailId.value = null; wlDetailError.value = '' }

// 0.54.30：节点详情打开期间支持 Esc 返回列表；el-dialog / el-message-box 打开时跳过
function wlDetailEscHandler(e) {
  if (e.key !== 'Escape') return
  const overlays = document.querySelectorAll('.el-overlay')
  for (const ov of overlays) {
    if (ov.offsetParent !== null &&
        (ov.querySelector('.el-dialog') || ov.querySelector('.el-message-box'))) {
      return
    }
  }
  closeWlDetail()
}
watch(wlDetail, (v) => {
  if (v) document.addEventListener('keydown', wlDetailEscHandler)
  else document.removeEventListener('keydown', wlDetailEscHandler)
})
onUnmounted(() => document.removeEventListener('keydown', wlDetailEscHandler))

// ---------------- PowerRes（电源通道绑定到被测设备） ----------------
/** PowerRes 子页签：nodes | pool | settings；默认资源视图 */
const prTab = ref('pool')
const PR_TABS = [
  { key: 'nodes', label: '节点视图' },
  { key: 'pool', label: '资源视图' },
  { key: 'settings', label: '设置' },
]
const prNodeId = ref('')
const prNodes = ref([]) // overview：仅有 power 资源或绑定的节点
const prItems = ref([])
/** 当前节点 inventory 的 rev（change_log 最新 id；0.54.44 增量预留） */
const prRev = ref(0)
/** 相对时间刷新基准（1s 推进，驱动「12s 前」类文案重渲染） */
const prNow = ref(Date.now())
/** 跨节点通道行缓存（资源视图总览用） */
const prAllItems = ref([])
const prDevSearch = ref('')
const prSelectedKey = ref('') // `${node_id}\0${power_dev}`
/** 资源视图节点下钻过滤；空=全部节点 */
const prPoolNodeFilter = ref('')
const prLoading = ref(false)
const prError = ref('')
const prUnsupported = ref(false) // 旧 TRES 无路由：404/405 降级
// 1.2.7：不再写死最低版本号，兼容性由接口探测（404/405）决定
const PR_UNSUPPORTED_HINT = '当前 TRES 后端未提供电源资源接口，请升级 TRES 后再使用'
const PR_NO_NODES_HINT = '该 TRES 没有节点上报电源资源'
const prBindDlg = reactive({
  visible: false,
  busy: false,
  power_dev: '',
  name: '',
  com: '',
  channel: null,
  endpoint: '',
  device_id: '',
  label: '',
  slot: '',
  modelFilter: '',
  keyword: '',
  bindingsLoading: false,
  location: '',
  driver: '',
})
/** 跨节点按 device_id 统计启用的电源绑定 */
const prBindPowerCounts = ref({})
/** 通道级「重启测试」对话框（进程内单例：同一时刻只允许一条） */
const prRebootDlg = reactive({
  visible: false,
  row: null,
  power_dev: '',
  channel: null,
  node_id: '',
  hold_ms: 3000,
  interval_s: 30,
  repeat: 20,
  status: null,
  starting: false,
  stopping: false,
})
let prRebootPollTimer = null
function stopPrRebootPoll() {
  if (prRebootPollTimer) {
    clearInterval(prRebootPollTimer)
    prRebootPollTimer = null
  }
}
function startPrRebootPoll() {
  stopPrRebootPoll()
  prRebootPollTimer = setInterval(async () => {
    try {
      const st = await api('/api/powerres/reboot-test/status')
      prRebootDlg.status = st
      if (!st || !st.running) stopPrRebootPoll()
    } catch (e) {
      stopPrRebootPoll()
    }
  }, 2000)
}
const prRebootEstimatedS = computed(() => {
  const n = Number(prRebootDlg.repeat) || 0
  const itv = Number(prRebootDlg.interval_s) || 0
  const hold = (Number(prRebootDlg.hold_ms) || 0) / 1000
  return Math.round(n * (hold + 2 + itv))
})
const prRebootEstimatedText = computed(() => {
  const t = prRebootEstimatedS.value
  if (!t) return '—'
  const m = Math.floor(t / 60)
  const s = t % 60
  return m > 0 ? (m + ' 分 ' + s + ' 秒') : (s + ' 秒')
})
const prRebootStatusText = computed(() => {
  const st = prRebootDlg.status
  if (!st) return ''
  const round = st.round || 0
  const total = st.total_rounds || 0
  const elapsed = st.elapsed_s || 0
  let tail = '等待首轮结果'
  if (st.last_result === 'ok') tail = '最近一次 OK'
  else if (st.last_result === 'failed') tail = '失败：' + (st.last_error || '未知原因')
  else if (!st.running && total) tail = st.cancelled ? '已停止' : '已结束'
  let leaseTail = ''
  if (st.lease && st.lease.holder) {
    const remain = prLeaseRemainingSec(st.lease)
    leaseTail = ' · 租约 ' + st.lease.holder
      + (remain != null ? '（剩 ' + remain + 's，每轮续约）' : '（每轮续约）')
  }
  return '第 ' + round + '/' + total + ' 次 · 已用 ' + elapsed + ' 秒 · ' + tail + leaseTail
})
const prAddDlg = reactive({
  visible: false,
  busy: false,
  node_id: '',
  power_dev: '',
  name: '',
  com: '',
  channel: '',
  endpoint: '',
  location: '',
  driver: '',
})

const prBindModelOptions = computed(() => collectModelClasses(devices.value || []))

const prDeviceOptions = computed(() => {
  const list = devices.value || []
  const slotUsed = Object.create(null)
  for (const d of list) {
    if (!d || !d.device_id) continue
    const n = Number(d.serial_ports)
    slotUsed[d.device_id] = Number.isFinite(n) && n >= 0 ? n : 0
  }
  return filterBindTargets(list, {
    model: prBindDlg.modelFilter,
    keyword: prBindDlg.keyword,
    slotUsed,
    powerBound: prBindPowerCounts.value,
    slotMax: PR_SLOT_MAX,
  })
})

const prStats = computed(() => {
  const items = (prAllItems.value && prAllItems.value.length)
    ? prAllItems.value
    : (prItems.value || [])
  const devs = new Set()
  let bound = 0
  for (const it of items) {
    if (it && it.power_dev) {
      const nid = it.node_id || prNodeId.value || ''
      devs.add(nid + '\0' + it.power_dev)
    }
    if (prRowBound(it) || prVirtualTarget.value(it)) bound += 1
  }
  return { devices: devs.size, channels: items.length, bound }
})

const prDeviceOverview = computed(() => prAggregateDevices(prAllItems.value || [], prVirtualTarget.value))

const prFilteredDevices = computed(() => {
  let list = prDeviceOverview.value || []
  if (prPoolNodeFilter.value) {
    list = list.filter((d) => d && d.node_id === prPoolNodeFilter.value)
  }
  return prFilterDeviceOverview(list, prDevSearch.value)
})

const prSelectedDevice = computed(() => {
  const key = prSelectedKey.value
  if (!key) return null
  // 只在当前节点筛选后的集合里取，避免「筛选 A 节点、详情显示 B 节点设备」
  let list = prDeviceOverview.value || []
  if (prPoolNodeFilter.value) {
    list = list.filter((d) => d && d.node_id === prPoolNodeFilter.value)
  }
  return list.find((d) => (d.node_id + '\0' + d.power_dev) === key) || null
})

const prSelectedChannels = computed(() => {
  const d = prSelectedDevice.value
  return (d && d.channel_rows) || []
})

const removingPower = ref(false)
async function removeAbsentPower(d) {
  if (!d || d.status !== 'absent' || removingPower.value || me.value?.role !== 'admin') return
  const channels = d.channel_rows.map(r => ({
    channel: r.channel, endpoint: r.endpoint ?? null, com: r.com ?? null,
    device_id: prBoundDeviceId(r) || null,
  })).sort((a, b) => a.channel - b.channel)
  const affected = channels.filter(c => c.device_id).map(c => 'CH' + c.channel + ' → ' + c.device_id)
  const impact = affected.length ? '将解除电源绑定 ' + affected.join('，') + '。' : ''
  removingPower.value = true
  try {
    await ElMessageBox.confirm(
      `确定删除 ${prNodeDisplayName(d.node_id)}（${d.node_id}）上的 ${d.power_dev}（${d.com}）共 ${channels.length} 路？` +
      impact + '保留被测设备和历史记录，不会操作硬件。重新接入后可重新登记，原绑定不会自动恢复。',
      '删除失效插线板', { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消' })
    const result = await api('/api/powerres/remove-absent', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ node_id: d.node_id, power_dev: d.power_dev, channels, confirm: true }),
    })
    ElMessage.success(`已删除 ${result.deleted} 路，解除 ${result.unbound} 条绑定`)
    if (prSelectedKey.value === prDeviceKey(d)) selectPrDevice(null)
    await loadPowerResOverview()
    await loadDevices()
  } catch (e) {
    if (e === 'cancel' || e === 'close') return
    ElMessage.error(e.apiMessage || e.message || String(e))
    await loadPowerResOverview()
  } finally { removingPower.value = false }
}

function prDeviceKey(row) {
  if (!row) return ''
  return String(row.node_id || '') + '\0' + String(row.power_dev || '')
}

function prDeviceStatusMeta(status) {
  if (status === 'online') return { type: 'success', label: '在线' }
  if (status === 'partial') return { type: 'warning', label: '部分在线' }
  if (status === 'failed') return { type: 'danger', label: '失败' }
  if (status === 'absent') return { type: 'danger', label: '设备未接' }
  return { type: 'info', label: '未知' }
}

/** 通道健康中文标签（主文案）；state 原文仅作次要信息 */
function prChannelHealthMeta(row) {
  const h = row && row.channel_health
  if (h === 'ok') return { text: '在线', type: 'success' }
  if (h === 'hub_absent') return { text: '设备未接', type: 'danger' }
  if (h === 'hub_offline') return { text: '设备离线', type: 'danger' }
  if (h === 'unregistered') return { text: '未注册', type: 'info' }
  if (h === 'stale_unknown') return { text: '待确认', type: 'warning' }
  return { text: '—', type: 'info' }
}

/** 插线板行摘要：在线 N/M，缺失时追加计数（全缺失只报缺失，不写「在线 0/4」） */
function prOnlineSummary(row) {
  if (!row) return '—'
  const total = Number(row.channels || 0)
  const absent = Number(row.absent_n || 0)
  const onlineN = Number(row.online_n != null ? row.online_n : (row.online_channels || 0))
  if (total > 0 && absent >= total) return `缺失 ${absent}/${total}`
  if (absent > 0) return `在线 ${onlineN}/${total} · 缺失 ${absent}`
  return `在线 ${onlineN}/${total}`
}

/** 1.2.4：电源状态陈旧分钟数（依赖 updated_at/stale_since 带 Z） */
function prStaleMinutes(row) {
  if (!row) return null
  const since = row.stale_since || row.updated_at
  if (!since) return null
  const t = Date.parse(since)
  if (!Number.isFinite(t)) return null
  return Math.max(1, Math.floor((Date.now() - t) / 60000))
}

function prStaleAlertText(row) {
  if (!row) return ''
  const absent = row.disabled_reason === 'device_absent'
    || String(row.device_state || '').toLowerCase() === 'absent'
    || row.channel_health === 'hub_absent'
  if (absent) {
    const err = row.error != null ? String(row.error).trim() : ''
    return err || ''
  }
  if (row.channel_health === 'stale_unknown') {
    const err = row.error != null ? String(row.error).trim() : ''
    if (err) return ''
    const mins = prStaleMinutes(row)
    if (mins == null) return ''
    return `${mins} 分钟未更新`
  }
  return ''
}

function prNodeDisplayName(nodeId) {
  const n = ((prNodes.value) || []).find((x) => x && x.node_id === nodeId)
  if (n) return n.display_name || n.node_id
  const w = ((wlNodes.value) || []).find((x) => x && x.node_id === nodeId)
  return (w && (w.display_name || w.node_id)) || nodeId || '—'
}

function selectPrDevice(row) {
  if (!row) {
    prSelectedKey.value = ''
    return
  }
  // 选中设备若不属于当前筛选节点，先把筛选切到该节点，避免「筛选 A、详情 B」
  if (row.node_id && prPoolNodeFilter.value && row.node_id !== prPoolNodeFilter.value) {
    prPoolNodeFilter.value = row.node_id
  }
  prSelectedKey.value = prDeviceKey(row)
  if (row.node_id && row.node_id !== prNodeId.value) {
    prNodeId.value = row.node_id
    // 同步当前节点通道表（绑定/动作仍走 prItems）
    loadPowerResInventory({ skipLoading: true })
  }
}

function switchPrTab(key) {
  if (prTab.value === key) return
  prTab.value = key
  if (key === 'pool' || key === 'nodes') {
    // 0.54.43：切页即刷新（静默，含 overview / 当前节点通道表 / 跨节点缓存）
    prKickRefresh()
  }
}

function drillPrNode(row) {
  if (!row || !row.node_id) return
  prNodeId.value = row.node_id
  prPoolNodeFilter.value = row.node_id
  prTab.value = 'pool'
  onPrNodeChange()
  loadPowerResAllInventories()
}

function clearPrPoolNodeFilter() {
  prPoolNodeFilter.value = ''
}

async function loadPowerResAllInventories() {
  if (prUnsupported.value) return
  const nodes = prNodes.value || []
  if (!nodes.length) {
    prAllItems.value = []
    return
  }
  const results = await Promise.all(nodes.map(async (n) => {
    try {
      const raw = await api('/api/powerres/inventory?node_id=' + encodeURIComponent(n.node_id))
      // 0.54.46：逐节点登记游标
      if (raw && typeof raw.rev === 'number') prIncrCursors.set(n.node_id, raw.rev)
      return prNormalizeInventory(raw).map((row) => ({
        ...row,
        node_id: row.node_id || n.node_id,
      }))
    } catch (e) {
      if (prIsUnsupportedStatus(e && e.status)) {
        prUnsupported.value = true
      }
      return []
    }
  }))
  prAllItems.value = results.flat()
  // 选中项失效时清空
  if (prSelectedKey.value) {
    const still = (prDeviceOverview.value || []).some(
      (d) => prDeviceKey(d) === prSelectedKey.value)
    if (!still) prSelectedKey.value = ''
  }
}

function prIsUnsupportedStatus(status) {
  return status === 404 || status === 405
}

function prNormalizeInventory(raw) {
  // 后端 list_inventory 直接返回数组；兼容 {items|inventory|channels: [...]} 兜底
  if (Array.isArray(raw)) return raw
  if (raw && Array.isArray(raw.items)) return raw.items
  if (raw && Array.isArray(raw.inventory)) return raw.inventory
  if (raw && Array.isArray(raw.channels)) return raw.channels
  return []
}

function prRowBound(row) {
  if (!row) return false
  if (row.bound && typeof row.bound === 'object') return true
  if (row.bound === true) return true
  return !!(row.bound_device_id || (row.bound && row.bound.device_id))
}

function prBoundDeviceId(row) {
  if (!row) return ''
  if (row.bound && typeof row.bound === 'object') return row.bound.device_id || ''
  return row.bound_device_id || ''
}

function prBoundSlot(row) {
  if (!row) return null
  if (row.bound && typeof row.bound === 'object') {
    return row.bound.slot != null ? row.bound.slot : null
  }
  return row.bound_slot != null ? row.bound_slot : null
}

function prDeviceName(deviceId) {
  if (!deviceId) return ''
  const d = (devices.value || []).find((x) => x && x.device_id === deviceId)
  return (d && (d.display_name || d.device_id)) || deviceId
}

function prBoundTargetText(row) {
  if (!prRowBound(row)) return '-'
  const did = prBoundDeviceId(row)
  const slot = prBoundSlot(row)
  const name = prDeviceName(did) || did || '?'
  return slot != null ? (name + '(' + slot + ')') : name
}

// ---- PT5a：权限收紧 + location/driver 展示 -------------------------------

function prIsAdmin() {
  return !!(me.value && me.value.role === 'admin')
}

/** 绑定目标设备的占用者 email（对照 me.email；只用真实 holder_email） */
function prBoundDeviceHolder(row) {
  const did = prBoundDeviceId(row)
  if (!did) return ''
  const d = (devices.value || []).find((x) => x && x.device_id === did)
  return (d && d.holder_email) || ''
}

/** 绑定目标设备被他人租用 → 电源动作禁用（admin 也不直通） */
function prActionLeaseBlocked(row) {
  if (!prRowBound(row)) return false
  const holder = prBoundDeviceHolder(row)
  if (!holder) return false
  return holder !== (me.value && me.value.email)
}

/** 来源：driver + com 组合，如 bull-gn315 · COM29 */
function prSourceText(row) {
  if (!row) return ''
  const parts = []
  if (row.driver) parts.push(String(row.driver))
  if (row.com) parts.push(String(row.com))
  return parts.join(' · ')
}

function prLocationText(row) {
  return (row && row.location) || '—'
}

/** 详情页：他人持有租约 → 禁操作；无租约可点（点击时 ensureDeviceLease）；admin 不直通 */
function devicePowerLeaseBlocked() {
  const d = devicePage.value
  if (!d) return false
  const holder = d.holder_email || ''
  if (!holder) return false
  return !d.lease_is_mine
}

/** 列表电源：他人持有 → 禁；无租约可点；admin 不直通 */
function listPowerLeaseBlocked(row) {
  if (!row) return false
  const holder = row.holder_email || ''
  if (!holder) return false
  return !row.lease_is_mine
}

// ---- Web 短租：能力卡三态 + 点击自动申请 5 分钟 ----
const leaseNowMs = ref(Date.now())
const leaseApplyBusy = ref(false)
const leaseRenewBusy = ref(false)
// 设备页「手动申请」TTL（5/30/60）；与 ensureDeviceLease 自动短租解耦（后者固定 5）
const deviceManualLeaseTtl = ref(5)
const DEVICE_MANUAL_LEASE_TTLS = [5, 30, 60]
let leaseTickTimer = null

function deviceLeaseRemainMs(d) {
  if (!d || !d.lease_expires_at) return 0
  const t = parseUtcDate(d.lease_expires_at)
  if (!t) return 0
  return Math.max(0, t.getTime() - leaseNowMs.value)
}

function deviceLeaseRemainText(d) {
  const ms = deviceLeaseRemainMs(d)
  const sec = Math.ceil(ms / 1000)
  if (sec <= 0) return '0 分钟'
  if (sec < 60) return sec + ' 秒'
  const m = Math.floor(sec / 60)
  const s = sec % 60
  return s ? (m + ' 分 ' + s + ' 秒') : (m + ' 分钟')
}

function leaseOriginLabel(origin) {
  const o = String(origin || '').trim().toLowerCase()
  if (o === 'web' || o === 'web_admin') return 'Web'
  if (o === 'agent') return 'Agent'
  if (o === 'node') return '端侧'
  if (o === 'invite') return '邀请'
  return o ? o : '—'
}

/** 占用表到期短格式 MM-DD HH:mm */
function leaseExpireShort(iso) {
  if (!iso) return '-'
  const d = parseUtcDate(iso)
  if (!d) return String(iso)
  const pad = (n) => String(n).padStart(2, '0')
  return pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes())
}

/** 占用表到期 tooltip：完整本地时间 + 剩余分钟 */
function leaseExpireTip(iso) {
  void leaseNowMs.value
  const full = formatLocal(iso)
  if (!iso) return full
  const d = parseUtcDate(iso)
  if (!d) return full
  const mins = Math.floor((d.getTime() - Date.now()) / 60000)
  const remain = mins <= 0 ? '已到期' : ('剩余 ' + mins + ' 分钟')
  return full + ' · ' + remain
}

function leaseStateTagType(state) {
  const s = String(state || '').toUpperCase()
  if (s === 'GRANTED') return 'success'
  if (s === 'EXPIRING') return 'warning'
  return 'info'
}

/** 申请人：name 空→仅邮箱；name≈email→仅一行姓名样式；否则两行 */
function leaseApplicantMode(row) {
  const name = String((row && row.name) || '').trim()
  const email = String((row && row.email) || '').trim()
  if (!name) return { mode: 'email', email }
  if (name.toLowerCase() === email.toLowerCase()) return { mode: 'name', name }
  return { mode: 'both', name, email }
}

function deviceLeaseBanner() {
  const d = devicePage.value
  if (!d) return null
  void leaseNowMs.value
  if (d.holder_email && !d.lease_is_mine) {
    return {
      kind: 'other',
      text: '已被 ' + d.holder_email + ' 租用 · 剩 ' + deviceLeaseRemainText(d),
      origin: d.lease_origin,
    }
  }
  if (d.lease_is_mine && d.lease_id) {
    return {
      kind: 'mine',
      text: '已租用（你）· 剩 ' + deviceLeaseRemainText(d),
      leaseId: d.lease_id,
      origin: d.lease_origin,
      expiresAt: d.lease_expires_at,
    }
  }
  if (d.status === 'offline' && d.force_claimable) {
    return { kind: 'none', text: '设备离线，可申请租约后通过 PowerCom 上电' }
  }
  return { kind: 'none', text: '操作前将自动申请 5 分钟短租' }
}

async function refreshDeviceLeaseFields(deviceId) {
  const id = String(deviceId || devicePageId.value || '').trim()
  if (!id) return null
  try {
    const row = await api('/api/devices/' + encodeURIComponent(id))
    if (devicePage.value && devicePage.value.device_id === id) {
      devicePage.value = {
        ...devicePage.value,
        holder_email: row.holder_email,
        lease_id: row.lease_id,
        lease_expires_at: row.lease_expires_at,
        lease_state: row.lease_state,
        lease_origin: row.lease_origin,
        lease_is_mine: row.lease_is_mine,
        status: row.status,
      }
    }
    // 同步列表行，避免列表电源 popover 过期
    const idx = (devices.value || []).findIndex((x) => x && x.device_id === id)
    if (idx >= 0) {
      devices.value[idx] = {
        ...devices.value[idx],
        holder_email: row.holder_email,
        lease_id: row.lease_id,
        lease_expires_at: row.lease_expires_at,
        lease_state: row.lease_state,
        lease_origin: row.lease_origin,
        lease_is_mine: row.lease_is_mine,
        status: row.status,
      }
    }
    return row
  } catch (e) {
    return null
  }
}

async function ensureDeviceLease(deviceId) {
  const id = String(deviceId || devicePageId.value || '').trim()
  if (!id) throw new Error('缺少设备 ID')
  await refreshDeviceLeaseFields(id)
  const d = (devicePage.value && devicePage.value.device_id === id)
    ? devicePage.value
    : (devices.value || []).find((x) => x && x.device_id === id)
  if (d && d.lease_is_mine && d.lease_id && deviceLeaseRemainMs(d) > 0) {
    return d
  }
  if (d && d.holder_email && !d.lease_is_mine) {
    const tip = '设备已被 ' + d.holder_email + ' 租用，暂不可操作'
    ElMessage.error(tip)
    const err = new Error(tip)
    err.status = 409
    err.code = 'DEVICE_BUSY'
    err.detail = { holder: d.holder_email, expires_at: d.lease_expires_at }
    throw err
  }
  if (leaseApplyBusy.value) {
    throw new Error('正在申请租约，请稍候')
  }
  leaseApplyBusy.value = true
  try {
    // 自动短租路径固定 5 分钟，故意不读 deviceManualLeaseTtl，避免与手动申请选择器行为分裂。
    const out = await api('/api/leases/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ device_id: id, ttl_minutes: 5, purpose: 'WebUI 操作' }),
    })
    await refreshDeviceLeaseFields(id)
    ElMessage.success('已申请 5 分钟短租')
    return out
  } catch (e) {
    if (e && (e.status === 409 || e.code === 'DEVICE_BUSY')) {
      const holder = (e.detail && e.detail.holder) || ''
      ElMessage.error(holder ? ('设备已被 ' + holder + ' 租用') : (e.apiMessage || e.message || '设备已被租用'))
      await refreshDeviceLeaseFields(id)
    }
    throw e
  } finally {
    leaseApplyBusy.value = false
  }
}

async function applyManualDeviceLease() {
  const id = String(devicePageId.value || '').trim()
  if (!id) return
  if (leaseApplyBusy.value) return
  const ttl = Number(deviceManualLeaseTtl.value) || 5
  leaseApplyBusy.value = true
  try {
    const grant = await api('/api/leases/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        device_id: id,
        ttl_minutes: ttl,
        purpose: 'WebUI 手动申请',
      }),
    })
    await refreshDeviceLeaseFields(id)
    const maxM = Number(settingsForm.lease_max_minutes) || 240
    const tip = ttl > maxM
      ? ('已申请（后端夹至 lease_max=' + maxM + ' 分钟）')
      : ('已申请 ' + ttl + ' 分钟租约')
    ElMessage.success(grant?.power_hint ? tip + '，请通过 PowerCom 上电' : tip)
  } catch (e) {
    if (e && (e.status === 409 || e.code === 'DEVICE_BUSY')) {
      const holder = (e.detail && e.detail.holder) || ''
      ElMessage.error(holder ? ('设备已被 ' + holder + ' 租用') : (e.apiMessage || e.message || '设备已被租用'))
      await refreshDeviceLeaseFields(id)
      return
    }
    ElMessage.error(String((e && (e.apiMessage || e.message)) || e))
  } finally {
    leaseApplyBusy.value = false
  }
}

async function renewLeaseById(leaseId, { refreshDeviceId = null } = {}) {
  const id = String(leaseId || '').trim()
  if (!id) return
  if (leaseRenewBusy.value) return
  leaseRenewBusy.value = true
  try {
    const body = await api('/api/leases/' + encodeURIComponent(id) + '/renew', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ extra_minutes: 30 }),
    })
    ElMessage.success('已续租 +30 分' + (body && body.expires_at ? (' · 到期 ' + formatLocal(body.expires_at)) : ''))
    await loadLeases()
    if (refreshDeviceId) await refreshDeviceLeaseFields(refreshDeviceId)
    else if (devicePage.value && devicePage.value.lease_id === id) {
      await refreshDeviceLeaseFields(devicePage.value.device_id)
    }
    await loadDevices()
  } catch (e) {
    ElMessage.error(String((e && (e.apiMessage || e.message)) || e))
  } finally {
    leaseRenewBusy.value = false
  }
}

async function renewMyDeviceLease() {
  const d = devicePage.value
  if (!d || !d.lease_id || !d.lease_is_mine) return
  await renewLeaseById(d.lease_id, { refreshDeviceId: d.device_id })
}

async function releaseLeaseById(leaseId, { refreshDeviceId = null } = {}) {
  const id = String(leaseId || '').trim()
  if (!id) return
  try {
    await api('/api/leases/' + encodeURIComponent(id) + '/release', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
    ElMessage.success('已释放租约')
    await loadLeases()
    if (refreshDeviceId) await refreshDeviceLeaseFields(refreshDeviceId)
    else if (devicePage.value && devicePage.value.lease_id === id) {
      await refreshDeviceLeaseFields(devicePage.value.device_id)
    }
    await loadDevices()
  } catch (e) {
    ElMessage.error(String((e && (e.apiMessage || e.message)) || e))
  }
}

async function releaseMyDeviceLease() {
  const d = devicePage.value
  if (!d || !d.lease_id || !d.lease_is_mine) return
  await releaseLeaseById(d.lease_id, { refreshDeviceId: d.device_id })
}

function isMyLeaseRow(row) {
  if (!me.value || !row) return false
  return !!row.email && row.email === me.value.email
}

function leaseMaxTip() {
  const maxM = Number(settingsForm.lease_max_minutes) || 240
  return '单次续 +30 分；到期不超过 lease_max=' + maxM + ' 分钟'
}

function healthDotClass(level) {
  const lv = String(level || '').toUpperCase()
  if (lv === 'L3') return 'sched-health-dot sched-health-dot--ok'
  if (lv === 'L2' || lv === 'L1') return 'sched-health-dot sched-health-dot--warn'
  if (lv) return 'sched-health-dot sched-health-dot--bad'
  return ''
}

function leaseComSummary(row) {
  const coms = (row && row.coms) || []
  if (!coms.length) return null
  const first = coms[0]
  const com = first.com || ('slot' + first.slot)
  const role = first.role ? ('@' + first.role) : ''
  const head = 'COM' + String(com).replace(/^COM/i, '') + role
  const extra = coms.length > 1 ? ' +' + (coms.length - 1) : ''
  const tip = coms.map((c) => {
    const name = c.com || ('slot' + c.slot)
    const parts = c.node_name ? [c.node_name, name] : [name]
    if (c.role) parts.push('role=' + c.role)
    if (c.baud != null) parts.push('baud=' + c.baud)
    return parts.join(' ')
  }).join('\n')
  const label = row.virtual ? com + extra : (coms.length > 2 ? head + extra : head)
  return { label, tip }
}

function leasePwrSummary(row) {
  const pwrs = (row && row.powercom) || []
  if (!pwrs.length) return null
  const first = pwrs[0]
  const head = 'PWR ' + (first.power_dev || '—') + (first.channel != null ? (' CH' + first.channel) : '')
  const tip = pwrs.map((p) => {
    const parts = [p.power_dev || '—']
    if (p.node_name) parts.unshift(p.node_name)
    if (p.channel != null) parts.push('CH' + p.channel)
    if (p.label) parts.push(p.label)
    if (p.endpoint) parts.push(p.endpoint)
    if (p.enabled === false) parts.push('disabled')
    return parts.join(' ')
  }).join('\n')
  const label = pwrs.length > 1 ? (head + ' +' + (pwrs.length - 1)) : head
  return { label, tip }
}

function leaseCapTags(row) {
  const s = row && row.caps_summary
  if (!s || typeof s !== 'object') return []
  const tags = []
  const push = (key, label) => {
    const v = s[key]
    if (v == null || v === '' || v === 'unavailable') return
    tags.push({ key, label: label + ':' + v })
  }
  push('adb', 'adb')
  push('serial', '串口')
  push('power', '电源')
  push('mode', '模式')
  return tags
}

async function maybeAutoReleaseExpiredLease() {
  const d = devicePage.value
  if (!d || !d.lease_is_mine || !d.lease_id) return
  if (deviceLeaseRemainMs(d) > 0) return
  try {
    await api('/api/leases/' + encodeURIComponent(d.lease_id) + '/release', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: 'ttl_elapsed' }),
    })
  } catch (e) { /* 幂等 */ }
  await refreshDeviceLeaseFields(d.device_id)
}

function startLeaseTick() {
  if (leaseTickTimer) return
  leaseTickTimer = setInterval(() => {
    leaseNowMs.value = Date.now()
    maybeAutoReleaseExpiredLease()
  }, 1000)
}

function stopLeaseTick() {
  if (leaseTickTimer) {
    clearInterval(leaseTickTimer)
    leaseTickTimer = null
  }
}

function listPowerN(row) {
  const s = row && row.serial
  if (!s || typeof s !== 'object') return null
  const n = s.power_n
  return (typeof n === 'number' && !Number.isNaN(n)) ? n : 0
}

function listPowerCache(deviceId) {
  const id = String(deviceId || '')
  if (!id) return { items: [], loading: false, error: '', loaded: false }
  if (!listPowerCapsCache[id]) {
    listPowerCapsCache[id] = { items: [], loading: false, error: '', loaded: false }
  }
  return listPowerCapsCache[id]
}

async function ensureListPowerCaps(deviceId) {
  const id = String(deviceId || '').trim()
  if (!id) return
  const c = listPowerCache(id)
  if (c.loaded || c.loading) return
  c.loading = true
  c.error = ''
  try {
    const raw = await api('/api/devices/' + encodeURIComponent(id) + '/capabilities')
    const items = (raw && Array.isArray(raw.items))
      ? raw.items.filter((it) => it && it.kind === 'power')
      : []
    c.items = items
    c.loaded = true
  } catch (e) {
    c.error = String((e && e.message) || e)
    c.items = []
    c.loaded = true
  } finally {
    c.loading = false
  }
}

function onListPowerPopoverShow(row) {
  if (!row || !row.device_id) return
  const n = listPowerN(row)
  if (n == null || n === 0) return
  ensureListPowerCaps(row.device_id)
}

function listPowerItemTitle(it) {
  const name = (it && (it.display_name || it.label || it.name)) || '—'
  let slot = null
  if (it && it.binding && it.binding.slot != null) slot = it.binding.slot
  else {
    const m = String((it && it.id) || '').match(/slot(\d+)/i)
    if (m) slot = m[1]
  }
  const ep = capEndpointText(it) || '—'
  return name + ' · slot' + (slot != null ? slot : '?') + ' · ' + ep
}

async function doListCapPower(row, item, actionKey) {
  const id = row && row.device_id
  if (!id) return
  if (listPowerLeaseBlocked(row)) {
    const holder = (row && row.holder_email) || '他人'
    ElMessage.error('设备已被 ' + holder + ' 租用，暂不可操作')
    return
  }
  try {
    await ensureDeviceLease(id)
  } catch (e) { return }
  const scope = 'list:' + id + ':' + ((item && item.id) || 'cap')
  if (actionKey === 'power_cycle') {
    try {
      await ElMessageBox.confirm(
        `确定对 ${id} 执行定时重启？\n断电保持间隔：${listPowerHoldMs.value || 3000} ms`,
        '重启确认',
        { type: 'warning', confirmButtonText: '重启', cancelButtonText: '取消' },
      )
    } catch (e) { return }
  }
  await runDeviceSerialAction(id, actionKey, { scope, hold_ms: listPowerHoldMs.value })
}

/** 行键：power_dev + channel（动作 loading / hold_ms / 失败相位） */
function prRowKey(row) {
  if (!row) return ''
  return String(row.power_dev || '') + '::' + String(row.channel)
}

const prHoldMs = reactive({})       // rowKey → number
const prActionBusy = reactive({})   // rowKey → bool
const prActionFail = reactive({})   // rowKey → { phase, code, message } | null

function prHoldFollowsHub(row) {
  if (!row) return false
  const v = row.restart_hold_ms
  return v != null && v !== '' && Number.isFinite(Number(v))
}

function prGetHoldMs(row) {
  // 已注册通道：跟随 hub 的 restart_hold_ms
  if (prHoldFollowsHub(row)) return Number(row.restart_hold_ms)
  const k = prRowKey(row)
  const v = prHoldMs[k]
  return (typeof v === 'number' && !Number.isNaN(v)) ? v : 3000
}

function prSetHoldMs(row, val) {
  if (prHoldFollowsHub(row)) return
  const k = prRowKey(row)
  let n = Number(val)
  if (!Number.isFinite(n)) n = 3000
  if (n < 500) n = 500
  if (n > 30000) n = 30000
  prHoldMs[k] = n
}

/** 开关绑定值：仅 on/off 可切换；未知态返回 false 且禁用 */
function prSwitchOn(row) {
  return String((row && row.state) || '').toLowerCase() === 'on'
}

function prSwitchKnown(row) {
  const st = String((row && row.state) || '').toLowerCase()
  return st === 'on' || st === 'off'
}

function prIsActionBusy(row) {
  return !!prActionBusy[prRowKey(row)]
}

function prFailPhase(row) {
  const f = prActionFail[prRowKey(row)]
  return f && f.phase ? f.phase : ''
}

function openPrDevicePage(deviceId) {
  if (!deviceId) return
  enterDevicePage(deviceId)
}
/** @deprecated 兼容旧名；请用 openPrDevicePage */
function openPrDevicePlaceholder(deviceId) {
  openPrDevicePage(deviceId)
}

function syncDeviceHash(deviceId) {
  const id = String(deviceId || '').trim()
  if (!id) return
  navigateAppRoute({ page: 'device', deviceId: id }, { replace: true, skipLoad: true, skipState: true })
}

function backToDeviceCenter() {
  devicePageId.value = ''
  devicePage.value = null
  devicePageError.value = ''
  if (tresHistoryDepth > 0 && history.state && history.state.tresNav) {
    history.back()
    return
  }
  const type = selectedDeviceType.value
  if (type) {
    navigateAppRoute({
      page: 'devices',
      deviceType: type,
      status: currentDevicesStatus(),
    }, { replace: true })
    return
  }
  navigateAppRoute({ page: 'devices', deviceType: null, status: 'all' }, { replace: true })
}

function goBindPowerRes() {
  ctrlresCard.value = 'powerres'
  navigateAppRoute({ page: 'ctrlres', ctrlresCard: 'powerres', extraQuery: currentCtrlresExtra() })
}

function resetAdbDebugState() {
  adbPanelOpen.value = false
  adbCmd.value = ''
  adbOut.value = null
  adbBusy.value = false
  adbErr.value = ''
  adbHistIdx.value = -1
}

async function enterDevicePage(deviceId, opts = {}) {
  const id = String(deviceId || '').trim()
  if (!id) return
  if (!opts.fromRoute) {
    await navigateAppRoute({ page: 'device', deviceId: id })
    return
  }
  active.value = 'device'
  devicePageId.value = id
  resetAdbDebugState()
  await refreshDevicePage()
}

const networkSaving = ref(false)
async function updateNetworkIdentity(action, row) {
  const d = devicePage.value
  if (!d || networkSaving.value) return
  const merge = action === 'merge'
  const alias = action === 'alias'
  const target = merge && !row.placeholder ? row.device_id : d.device_id
  const source = target === d.device_id ? row.device_id : d.device_id
  const message = merge
    ? `保留 ${target}，将 ${source} 的串口、电源和 MAC 别名归入此设备，并退役重复记录。请核对两张网卡确实属于同一块板。历史记录保留在原 ID 下。`
    : alias ? `确认 ${row.mac} 属于此设备？确认后此地址可单独用于匹配设备。请先排除随机 MAC 或多设备共用的地址。`
    : `将 ${row.iface}（${row.mac}）设为主网卡，旧 MAC 保留为别名。ADB 地址保持不变。`
  try {
    await ElMessageBox.confirm(message, merge ? '合并设备' : alias ? '确认别名' : '设置主网卡', {
      type: 'warning', confirmButtonText: merge ? '确认合并' : '确定', cancelButtonText: '取消',
    })
    networkSaving.value = true
    await api('/api/devices/' + encodeURIComponent(target) + '/network-identity', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(merge ? { action, source } : { action, mac: row.mac }),
    })
    ElMessage.success(merge ? '已合并，保留 ' + target : alias ? '别名已确认' : '主网卡已更新')
    await enterDevicePage(target)
    await loadDevices()
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '操作失败')
  } finally { networkSaving.value = false }
}

async function refreshDevicePage() {
  const id = devicePageId.value
  if (!id) return
  devicePageLoading.value = true
  devicePageError.value = ''
  devicePowerAlert.value = ''
  try {
    devicePage.value = await api('/api/devices/' + encodeURIComponent(id))
  } catch (e) {
    devicePage.value = null
    devicePageError.value = (e && e.status === 404)
      ? '设备不存在或已移除'
      : String((e && e.message) || e)
    deviceCaps.value = { enabled: true, items: [], revision: 0 }
    deviceSerial.value = null
    devicePowerBindings.value = []
    devicePowerInventory.value = []
    devicePowerNodeId.value = ''
    devicePowerNodeSource.value = ''
    devicePowerNodePicking.value = false
    devicePageLoading.value = false
    return
  } finally {
    devicePageLoading.value = false
  }
  await Promise.all([
    loadDeviceCaps(),
    loadDeviceSerial(),
    loadDevicePowerBindings(),
  ])
  await resolveDevicePowerNodeAndInventory({ keepManual: false })
}

async function loadDeviceCaps() {
  const id = devicePageId.value
  if (!id) return
  deviceCapsLoading.value = true
  try {
    const raw = await api('/api/devices/' + encodeURIComponent(id) + '/capabilities')
    if (raw && raw.enabled === false) {
      deviceCaps.value = { enabled: false, items: [], revision: 0 }
    } else {
      deviceCaps.value = {
        enabled: true,
        items: Array.isArray(raw && raw.items) ? raw.items : [],
        revision: (raw && raw.revision) || 0,
      }
    }
  } catch (e) {
    deviceCaps.value = { enabled: true, items: [], revision: 0 }
    if (e && e.status !== 404) ElMessage.error('能力：' + String(e.message || e))
  } finally {
    deviceCapsLoading.value = false
  }
}

async function loadDeviceSerial() {
  const id = devicePageId.value
  if (!id) return
  deviceSerialLoading.value = true
  try {
    deviceSerial.value = await api('/api/devices/' + encodeURIComponent(id) + '/serial')
  } catch (e) {
    deviceSerial.value = null
    if (e && e.status !== 404) ElMessage.error('串口：' + String(e.message || e))
  } finally {
    deviceSerialLoading.value = false
  }
}

async function loadDevicePowerBindings() {
  const id = devicePageId.value
  if (!id) return
  devicePowerLoading.value = true
  try {
    let nodes = prNodes.value || []
    if (!nodes.length) {
      try {
        const raw = await api('/api/powerres/overview')
        nodes = (raw && Array.isArray(raw.nodes)) ? raw.nodes : []
        prNodes.value = nodes
      } catch (e) {
        nodes = []
      }
    }
    const out = []
    await Promise.all(nodes.map(async (n) => {
      try {
        const rows = await api('/api/powerres/bindings?node_id=' + encodeURIComponent(n.node_id))
        for (const b of (Array.isArray(rows) ? rows : [])) {
          if (b && b.device_id === id) {
            out.push({
              ...b,
              node_name: n.display_name || n.node_id,
            })
          }
        }
      } catch (e) { /* 单节点失败忽略 */ }
    }))
    out.sort((a, b) => String(a.power_dev || '').localeCompare(String(b.power_dev || ''))
      || (Number(a.channel) - Number(b.channel)))
    devicePowerBindings.value = out
  } catch (e) {
    devicePowerBindings.value = []
  } finally {
    devicePowerLoading.value = false
  }
}

/**
 * 从串口 caps 推断 node_id：ports[].node_id 或 enrich 后的 ports[].binding.node_id；
 * 取非空出现次数最多者（并列取先出现的）。
 */
function inferNodeIdFromSerialPorts(serialPayload) {
  const ports = serialPayload && Array.isArray(serialPayload.ports) ? serialPayload.ports : []
  const counts = Object.create(null)
  const order = []
  for (const p of ports) {
    if (!p) continue
    let nid = p.node_id
    if (!nid && p.binding && p.binding.node_id) nid = p.binding.node_id
    nid = nid != null ? String(nid).trim() : ''
    if (!nid) continue
    if (!Object.prototype.hasOwnProperty.call(counts, nid)) {
      counts[nid] = 0
      order.push(nid)
    }
    counts[nid] += 1
  }
  if (!order.length) return ''
  let best = order[0]
  let bestN = counts[best]
  for (let i = 1; i < order.length; i++) {
    const id = order[i]
    if (counts[id] > bestN) {
      best = id
      bestN = counts[id]
    }
  }
  return best
}

function devicePowerNodeLabel(nodeId) {
  const nid = String(nodeId || '').trim()
  if (!nid) return ''
  const nodes = prNodes.value || []
  const hit = nodes.find((n) => n && n.node_id === nid)
  if (hit) return hit.display_name || hit.node_id
  const b = (devicePowerBindings.value || []).find((x) => x && x.node_id === nid)
  if (b && b.node_name) return b.node_name
  return nid
}

async function ensurePowerResOverviewNodes() {
  let nodes = prNodes.value || []
  if (nodes.length) return nodes
  try {
    const raw = await api('/api/powerres/overview')
    nodes = (raw && Array.isArray(raw.nodes)) ? raw.nodes : []
    prNodes.value = nodes
  } catch (e) {
    nodes = []
  }
  return nodes
}

/**
 * 节点归属：① 串口 ports 众数 node_id → ② 本机 PowerRes binding → ③ 强制手选。
 * keepManual：刷新时若用户已手选则保留。
 */
async function resolveDevicePowerNodeAndInventory(opts) {
  const keepManual = !!(opts && opts.keepManual)
  await ensurePowerResOverviewNodes()

  if (keepManual && devicePowerNodeSource.value === 'manual' && devicePowerNodeId.value) {
    devicePowerNodePicking.value = false
    await loadDevicePowerInventory()
    return
  }

  const fromSerial = inferNodeIdFromSerialPorts(deviceSerial.value)
  if (fromSerial) {
    devicePowerNodeId.value = fromSerial
    devicePowerNodeSource.value = 'serial'
    devicePowerNodePicking.value = false
    await loadDevicePowerInventory()
    return
  }

  const binds = devicePowerBindings.value || []
  if (binds.length && binds[0].node_id) {
    devicePowerNodeId.value = String(binds[0].node_id)
    devicePowerNodeSource.value = 'binding'
    devicePowerNodePicking.value = false
    await loadDevicePowerInventory()
    return
  }

  // 无推断 → 强制手选
  devicePowerNodeId.value = ''
  devicePowerNodeSource.value = ''
  devicePowerNodePicking.value = true
  devicePowerInventory.value = []
}

async function loadDevicePowerInventory() {
  const nid = String(devicePowerNodeId.value || '').trim()
  if (!nid) {
    devicePowerInventory.value = []
    return
  }
  devicePowerInvLoading.value = true
  try {
    const raw = await api('/api/powerres/inventory?node_id=' + encodeURIComponent(nid))
    devicePowerInventory.value = prNormalizeInventory(raw)
  } catch (e) {
    devicePowerInventory.value = []
    if (e && e.status !== 404) {
      ElMessage.error('电源通道：' + String((e && e.message) || e))
    }
  } finally {
    devicePowerInvLoading.value = false
  }
}

async function refreshDevicePowerCard() {
  await loadDevicePowerBindings()
  await resolveDevicePowerNodeAndInventory({ keepManual: true })
}

function onDevicePowerNodePick(nid) {
  const id = String(nid || '').trim()
  devicePowerNodeId.value = id
  devicePowerNodeSource.value = id ? 'manual' : ''
  devicePowerNodePicking.value = !id
  if (id) loadDevicePowerInventory()
  else devicePowerInventory.value = []
}

function startDevicePowerNodeReselect() {
  devicePowerNodePicking.value = true
  ensurePowerResOverviewNodes()
}

const deviceCapsByKind = computed(() => {
  const items = (deviceCaps.value && deviceCaps.value.items) || []
  const order = ['adb', 'serial.io', 'power', 'mode']
  const groups = {}
  for (const k of order) groups[k] = []
  for (const it of items) {
    const k = (it && it.kind) || 'other'
    if (!groups[k]) groups[k] = []
    groups[k].push(it)
  }
  return order.filter((k) => (groups[k] || []).length).map((k) => ({
    kind: k,
    label: ({ adb: 'ADB', 'serial.io': '串口', power: '电源', mode: '模式' })[k] || k,
    items: groups[k],
  }))
})

/** 设备页能力区扁平顺序：ADB → 串口 → 电源（mode 排最后） */
const deviceCapsFlat = computed(() => {
  const items = (deviceCaps.value && deviceCaps.value.items) || []
  const order = { adb: 0, 'serial.io': 1, power: 2, mode: 3 }
  return items.slice().sort((a, b) => {
    const ka = order[(a && a.kind)] != null ? order[a.kind] : 9
    const kb = order[(b && b.kind)] != null ? order[b.kind] : 9
    return ka - kb
  })
})

const deviceSerialPorts = computed(() => {
  const ports = deviceSerial.value && deviceSerial.value.ports
  return Array.isArray(ports) ? ports : []
})

/** 非 admin：电源绑定只读摘要 */
function openDevicePowerBindings() {
  devicePowerConfigOpen.value = ['config']
  nextTick(() => document.querySelector('.dev-power-config')?.scrollIntoView({block: 'start'}))
}

const devicePowerBindSummary = computed(() => {
  const rows = devicePowerBindings.value || []
  if (!rows.length) return '未绑定电源通道'
  const parts = rows.map((r) => {
    const name = (r.power_dev || '?') + ' CH' + r.channel
    const loc = r.location ? ('（' + r.location + '）') : ''
    return name + loc
  })
  return '已绑定 ' + rows.length + ' 路：' + parts.join('；')
})

/** 头栏/电源卡展示用节点名（优先当前选中节点） */
const devicePageNodeName = computed(() => {
  if (devicePowerNodeId.value) return devicePowerNodeLabel(devicePowerNodeId.value)
  const b = (devicePowerBindings.value || [])[0]
  if (b && b.node_name) return b.node_name
  const items = (deviceCaps.value && deviceCaps.value.items) || []
  for (const it of items) {
    if (it && it.binding && it.binding.node_id) {
      return devicePowerNodeLabel(it.binding.node_id) || it.binding.node_id
    }
  }
  return ''
})

/** 本机已启用电源绑定数（停用行不计，上限与后端 MAX_POWER_CHANNELS 对齐） */
const devicePowerEnabledBindCount = computed(() =>
  countEnabledPowerBindings(devicePowerBindings.value),
)
/** 已达 3 路 enabled 绑定时阻止继续新增 */
const devicePowerBindAtLimit = computed(() =>
  powerChannelBindBlocked(devicePowerBindings.value),
)
const devicePowerBindLimitHint = computed(() =>
  powerChannelBindBlockReason(devicePowerBindings.value),
)

/** 可绑定通道：未绑本机（未绑优先，其次已绑他机） */
const devicePowerCandidates = computed(() => {
  const id = devicePageId.value
  const rows = (devicePowerInventory.value || []).filter((row) => {
    const bid = prBoundDeviceId(row)
    return !bid || bid !== id
  })
  rows.sort((a, b) => {
    const aBound = !!prBoundDeviceId(a)
    const bBound = !!prBoundDeviceId(b)
    if (aBound !== bBound) return aBound ? 1 : -1
    const pd = String(a.power_dev || '').localeCompare(String(b.power_dev || ''))
    if (pd) return pd
    return Number(a.channel) - Number(b.channel)
  })
  return rows
})

/** 本机无绑定且节点下无任何 inventory → 空态 */
const devicePowerFullEmpty = computed(() => {
  if (!devicePowerNodeId.value) return false
  if ((devicePowerBindings.value || []).length) return false
  return !(devicePowerInventory.value || []).length
})

function devicePageIp(dev) {
  if (!dev) return '—'
  if (dev.ip) return dev.ip
  const adb = String(dev.adb_address || '')
  const m = adb.match(/^([^:]+):/)
  return m ? m[1] : '—'
}

function capEndpointText(item) {
  const t = item && item.transport
  const b = item && item.binding
  return (t && t.endpoint) || (b && b.endpoint) || (t && t.port_name) || (b && b.com) || ''
}

function capKindLabel(kind) {
  return ({ adb: 'ADB', 'serial.io': '串口', power: '电源', mode: '模式' })[kind] || kind || '—'
}

function capSourceLabel(item) {
  const src = item && item.source
  if (src === 'observed') return '端口目录观测'
  if (src === 'powerres') return 'PowerRes'
  if (src === 'declared') return '声明端口'
  if (src === 'auto-bound') return '自动绑定'
  return src || '声明端口'
}

function capConstraintText(item) {
  const c = (item && item.constraints) || {}
  const parts = []
  if (c.read_only) parts.push('只读')
  if (c.shared_endpoint || c.shared) parts.push('共享')
  const src = capSourceLabel(item)
  if (src) parts.push(src)
  return parts.join(' / ') || '—'
}

function capConstraintOnly(item) {
  const c = (item && item.constraints) || {}
  const parts = []
  if (c.read_only) parts.push('只读')
  if (c.shared_endpoint || c.shared) parts.push('共享')
  return parts.join(' / ')
}

function capHealthText(item) {
  const h = item && item.health
  if (!h) return ''
  return h.state || ''
}
/** 能力卡健康失败原因（ADB 等；有值才显示） */
function capHealthError(item) {
  const h = item && item.health
  return (h && h.error) || ''
}

function capMatchSerialPort(item) {
  const ports = deviceSerialPorts.value || []
  if (!ports.length || !item) return null
  const ep = String(capEndpointText(item) || '').toLowerCase()
  const slot = item.binding && item.binding.slot
  const com = (item.binding && (item.binding.com || item.binding.com_key)) || ''
  return ports.find((p) => {
    if (slot != null && p.slot === slot) return true
    if (ep && String(p.endpoint || p.port_name || '').toLowerCase() === ep) return true
    if (com && String(p.port_name || p.com || '').toLowerCase() === String(com).toLowerCase()) return true
    return false
  }) || null
}

function capHolderText(item) {
  const busy = deviceSerial.value && deviceSerial.value.busy
  if (!busy) return ''
  const port = capMatchSerialPort(item)
  const slot = (item && item.binding && item.binding.slot != null)
    ? item.binding.slot
    : (port && port.slot)
  if (slot == null || busy.slot !== slot) return ''
  return busy.holder || busy.held_by || 'busy'
}

function capActionsEnabled(item) {
  const st = item && item.status
  return st === 'available' || st === 'degraded' || st === 'ready'
}

function capPowerMeta(item) {
  const b = (item && item.binding) || {}
  const ep = capEndpointText(item)
  const binds = devicePowerBindings.value || []
  let row = binds.find((x) => ep && String(x.endpoint || '') === String(ep)) || null
  if (!row && (b.power_dev != null || b.channel != null)) {
    row = binds.find((x) =>
      String(x.power_dev || '') === String(b.power_dev || '')
      && Number(x.channel) === Number(b.channel),
    ) || null
  }
  const inv = devicePowerInventory.value || []
  let invRow = null
  if (ep) invRow = inv.find((x) => String(x.endpoint || '') === String(ep)) || null
  if (!invRow && (b.power_dev != null || (row && row.power_dev != null))) {
    const pd = (row && row.power_dev) || b.power_dev
    const ch = (row && row.channel) != null ? row.channel : b.channel
    invRow = inv.find((x) =>
      String(x.power_dev || '') === String(pd || '')
      && Number(x.channel) === Number(ch),
    ) || null
  }
  const powerDev = (row && row.power_dev) || b.power_dev || (invRow && invRow.power_dev) || ''
  const channel = (row && row.channel != null) ? row.channel
    : (b.channel != null ? b.channel : (invRow && invRow.channel))
  return {
    power_dev: powerDev,
    channel,
    slot: (row && row.slot != null) ? row.slot : (b.slot != null ? b.slot : null),
    location: (row && row.location) || (invRow && invRow.location) || '',
    source: prSourceText(row || invRow || { driver: null, com: b.com }) || (b.source || ''),
    enabled: row ? row.enabled !== false : (invRow && invRow.enabled != null ? invRow.enabled !== false : null),
    label: (row && row.label) || item.label || '',
    // 备注优先读本页绑定行（保存后立即可见）；无匹配行时回退能力快照 binding.note
    note: row ? (row.note || '') : (b.note || ''),
    restart_hold_ms: (item && item.restart_hold_ms != null) ? item.restart_hold_ms
      : (row && row.restart_hold_ms != null) ? row.restart_hold_ms
        : (invRow && invRow.restart_hold_ms != null) ? invRow.restart_hold_ms : null,
  }
}

function capRestartHoldMs(item) {
  const meta = capPowerMeta(item)
  if (meta.restart_hold_ms == null || meta.restart_hold_ms === '') return null
  const n = Number(meta.restart_hold_ms)
  return Number.isFinite(n) ? n : null
}

function capRestartHoldText(item) {
  const n = capRestartHoldMs(item)
  return n == null ? '—' : (n + ' ms·跟随端侧')
}

function capSerialConsoleTarget(item) {
  const b = (item && item.binding) || {}
  const ep = capEndpointText(item)
  if (b.node_id && b.slot != null) {
    return {
      mode: 'wl',
      row: {
        node_id: b.node_id,
        slot: b.slot,
        com: b.com || b.com_key,
        com_name: b.com || b.com_key,
        tty: b.com || b.com_key || '',
        endpoint: b.endpoint || ep,
        shell_reachable: true,
      },
    }
  }
  if (b.node_id && ep) {
    return {
      mode: 'port',
      row: {
        node_id: b.node_id,
        slot: b.slot,
        endpoint: ep,
        com: b.com || b.com_key,
      },
    }
  }
  const port = capMatchSerialPort(item)
  if (port && port.node_id && port.slot != null) {
    return {
      mode: 'wl',
      row: {
        node_id: port.node_id,
        slot: port.slot,
        com: port.port_name || port.com,
        endpoint: port.endpoint || ep,
        shell_reachable: true,
      },
    }
  }
  if (port && port.node_id && (port.endpoint || ep)) {
    return {
      mode: 'port',
      row: {
        node_id: port.node_id,
        slot: port.slot,
        endpoint: port.endpoint || ep,
        com: port.port_name || port.com,
      },
    }
  }
  return null
}

async function openCapSerialConsole(item) {
  const target = capSerialConsoleTarget(item)
  if (!target) {
    ElMessage.warning('该端口未绑定节点')
    return
  }
  if (devicePowerLeaseBlocked()) {
    ElMessage.error('设备已被他人租用，暂不可打开串口控制台')
    return
  }
  try {
    await ensureDeviceLease(devicePageId.value)
  } catch (e) { return }
  if (target.mode === 'wl') openWlShell(target.row)
  else openPortConsole(target.row)
}

function capKindActions(item) {
  return Array.isArray(item && item.actions) ? item.actions.filter((a) => a && a.enabled !== false) : []
}

function isPowerActionKey(key) {
  return key === 'power_on' || key === 'power_off' || key === 'power_cycle'
}

function deviceActionKey(scope, key) {
  return String(scope || '') + '|' + String(key || '')
}

function deviceIsActionBusy(scope, key) {
  return !!deviceActionBusy[deviceActionKey(scope, key)] || !!deviceActionBusy[deviceActionKey(scope, '*')]
}

function deviceFailPhase(scope, key) {
  const f = deviceActionFail[deviceActionKey(scope, key)] || deviceActionFail[deviceActionKey(scope, '*')]
  return f && f.phase ? f.phase : ''
}

async function runDeviceSerialAction(deviceId, actionKey, opts) {
  const scope = (opts && opts.scope) || actionKey
  const busyKey = deviceActionKey(scope, '*')
  if (deviceActionBusy[busyKey]) return
  const holdMs = (opts && opts.hold_ms != null) ? Number(opts.hold_ms) : Number(deviceHoldMs.value) || 3000
  const body = {
    slot: opts?.slot,
    action_key: actionKey,
    wait_ms: 3000,
    dry_run: false,
  }
  // power_off / power_cycle 强制 confirm；power_on 不带（断电残窗可立刻补偿）
  if (actionKey === 'power_off' || actionKey === 'power_cycle' || actionKey === 'mode_edl') {
    body.confirm = true
  }
  if (actionKey === 'power_cycle') body.hold_ms = holdMs
  deviceActionBusy[busyKey] = true
  deviceActionFail[busyKey] = null
  try {
    const out = await api('/api/devices/' + encodeURIComponent(deviceId) + '/serial/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    if (out && out.result === 'fail') {
      const phase = out.phase || ''
      const code = out.error_code || out.code || ''
      const msg = out.error || out.message || '动作失败'
      deviceActionFail[busyKey] = { phase, code, message: msg }
      let tip = (code ? code + ': ' : '') + msg
      if (phase === 'power_off') tip = '关机指令失败，设备可能仍通电。' + tip
      if (phase === 'power_on') tip = '重启中途失败：设备可能处于断电；请立即点「补偿开」。' + tip
      ElMessage.error(tip)
      return
    }
    ElMessage.success(
      actionKey === 'power_on' ? '已开'
        : actionKey === 'power_off' ? '已关'
          : actionKey === 'power_cycle' ? ('已重启（间隔 ' + holdMs + ' ms）')
            : ((opts && opts.okText) || '动作成功'),
    )
    try { await loadDeviceSerial() } catch (e) { /* ignore */ }
    try { await loadDeviceCaps() } catch (e) { /* ignore */ }
  } catch (e) {
    if (e === 'cancel' || (e && e.message === 'cancel')) return
    const code = (e && e.code) || ''
    let tip = String((e && e.message) || e)
    if (code === 'POWER_SLOT_REQUIRED' && !body.slot && e.detail?.ports?.length) {
      const ports = e.detail.ports
      const names = ports.map(p => p.slot + ' · ' + (p.label || '电源')).join('，')
      try {
        const { value } = await ElMessageBox.prompt(names, '选择 ' + actionKey + ' 的槽位', {
          inputValidator: v => ports.some(p => String(p.slot) === v) || '请输入列出的槽位号',
        })
        deviceActionBusy[busyKey] = false
        await runDeviceSerialAction(deviceId, actionKey, { ...opts, slot: Number(value) })
      } catch { /* 取消 */ }
      return
    }
    if (code === 'SERIAL_BUSY') {
      const holder = e.detail && (e.detail.holder || e.detail.held_by)
      tip = holder ? ('通道被 ' + holder + ' 占用') : ('SERIAL_BUSY：' + tip)
    } else if (code === 'POWER_DISABLED') {
      tip = '该通道已停用'
    } else if (code === 'CONFIRM_REQUIRED') {
      tip = '需要确认'
    }
    deviceActionFail[busyKey] = { phase: '', code, message: tip }
    ElMessage.error(tip)
  } finally {
    deviceActionBusy[busyKey] = false
  }
}

async function doDeviceCapPower(item, actionKey) {
  const id = devicePageId.value
  if (!id) return
  if (devicePowerLeaseBlocked()) {
    ElMessage.error('设备已被他人租用，暂不可操作电源')
    return
  }
  try {
    await ensureDeviceLease(id)
  } catch (e) { return }
  const scope = (item && item.id) || 'cap'
  const holdMs = capRestartHoldMs(item)
  const holdForAction = holdMs != null ? holdMs : (Number(deviceHoldMs.value) || 3000)
  if (actionKey === 'power_cycle') {
    try {
      await ElMessageBox.confirm(
        `确定对 ${id} 执行定时重启？\n断电保持间隔：${holdForAction} ms` + (holdMs != null ? '（跟随端侧）' : ''),
        '重启确认',
        { type: 'warning', confirmButtonText: '重启', cancelButtonText: '取消' },
      )
    } catch (e) { return }
  }
  await runDeviceSerialAction(id, actionKey, { scope, slot: item?.slot ?? item?.source?.slot, hold_ms: holdForAction })
}

async function doDeviceCapAction(item, action) {
  const id = devicePageId.value
  if (!id || !action) return
  const key = action.action_key
  if (isPowerActionKey(key)) {
    await doDeviceCapPower(item, key)
    return
  }
  if (key === 'adb_shell' || (action && action.exec_mode === 'adb_exec') || (item && item.kind === 'adb')) {
    if (devicePowerLeaseBlocked()) {
      ElMessage.error('设备已被他人租用，暂不可操作')
      return
    }
    try { await ensureDeviceLease(id) } catch (e) { return }
    adbPanelOpen.value = true
    return
  }
  if (devicePowerLeaseBlocked()) {
    ElMessage.error('设备已被他人租用，暂不可操作')
    return
  }
  try { await ensureDeviceLease(id) } catch (e) { return }
  await runDeviceSerialAction(id, key, {
    slot: item?.slot,
    scope: (item && item.id) || key,
    okText: action.display_name || key,
  })
}

function setAdbQuickCmd(cmd) {
  adbCmd.value = cmd
}

function clearAdbOut() {
  adbOut.value = null
  adbErr.value = ''
}

async function copyAdbOut() {
  const o = adbOut.value
  if (!o) return
  const text = (o.stdout || '') + (o.stderr ? ('\n[stderr]\n' + o.stderr) : '')
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制输出')
  } catch (e) {
    ElMessage.error('复制失败')
  }
}

/** 极简 SGR → HTML（仅 30/90 色系 + reset；keep_ansi 时用） */
function escapeHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}
const ADB_SGR_FG = {
  30: '#484f58', 31: '#ff7b72', 32: '#3fb950', 33: '#d29922',
  34: '#58a6ff', 35: '#bc8cff', 36: '#39c5cf', 37: '#b1bac4',
  90: '#6e7681', 91: '#ffa198', 92: '#56d364', 93: '#e3b341',
  94: '#79c0ff', 95: '#d2a8ff', 96: '#56d4dd', 97: '#f0f6fc',
}
function renderAdbAnsiHtml(text) {
  const re = /\x1b\[([0-9;]*)m/g
  const src = String(text || '')
  let html = ''
  let last = 0
  let color = ''
  let m
  const wrap = (chunk) => {
    const esc = escapeHtml(chunk)
    return color ? ('<span style="color:' + color + '">' + esc + '</span>') : esc
  }
  while ((m = re.exec(src))) {
    html += wrap(src.slice(last, m.index))
    last = m.index + m[0].length
    const codes = (m[1] || '0').split(';').map((x) => parseInt(x, 10) || 0)
    for (const c of codes) {
      if (c === 0) color = ''
      else if (ADB_SGR_FG[c]) color = ADB_SGR_FG[c]
    }
  }
  html += wrap(src.slice(last))
  return html
}

const adbOutHtml = computed(() => {
  const o = adbOut.value
  if (!o) return ''
  const body = (o.stdout_raw || o.stdout || '') + (o.stderr ? ('\n[stderr]\n' + o.stderr) : '')
  if (adbKeepAnsi.value) return renderAdbAnsiHtml(body)
  return escapeHtml(body)
})

function onAdbCmdKeydown(ev) {
  if (ev.key === 'Enter') {
    ev.preventDefault()
    runDeviceAdbExec({ command: adbCmd.value })
    return
  }
  if (ev.key === 'ArrowUp') {
    ev.preventDefault()
    if (!adbHistory.value.length) return
    const next = adbHistIdx.value < 0 ? 0 : Math.min(adbHistIdx.value + 1, adbHistory.value.length - 1)
    adbHistIdx.value = next
    adbCmd.value = adbHistory.value[next] || ''
    return
  }
  if (ev.key === 'ArrowDown') {
    ev.preventDefault()
    if (adbHistIdx.value <= 0) {
      adbHistIdx.value = -1
      adbCmd.value = ''
      return
    }
    adbHistIdx.value -= 1
    adbCmd.value = adbHistory.value[adbHistIdx.value] || ''
  }
}

async function runDeviceAdbExec(opts) {
  const id = devicePageId.value
  const command = String((opts && opts.command != null) ? opts.command : adbCmd.value || '').trim()
  if (!id || !command) {
    ElMessage.warning('请输入 ADB 命令')
    return
  }
  if (adbBusy.value) return
  if (devicePowerLeaseBlocked()) {
    ElMessage.error('设备已被他人租用，暂不可执行 ADB')
    return
  }
  try {
    await ensureDeviceLease(id)
  } catch (e) { return }
  adbBusy.value = true
  adbErr.value = ''
  try {
    const body = { command }
    if (opts && opts.confirm) body.confirm = true
    if (opts && opts.timeout_ms != null) body.timeout_ms = opts.timeout_ms
    if (adbKeepAnsi.value || (opts && opts.keep_ansi)) body.keep_ansi = true
    const out = await api('/api/devices/' + encodeURIComponent(id) + '/adb/exec', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    adbOut.value = out || null
    pushAdbHistory(command)
    if (out && out.result === 'fail') {
      ElMessage.error((out.error_code || out.code || 'ADB') + ': ' + (out.error || out.message || '执行失败'))
    }
  } catch (e) {
    if (e === 'cancel' || (e && e.message === 'cancel')) return
    const code = (e && e.code) || ''
    if (code === 'ADB_CONFIRM_REQUIRED') {
      try {
        await ElMessageBox.confirm(
          '该命令可能有破坏性，确认在设备上执行？\n' + command,
          'ADB 二次确认',
          { type: 'warning', confirmButtonText: '确认执行', cancelButtonText: '取消' },
        )
      } catch (ce) { return }
      adbBusy.value = false
      await runDeviceAdbExec({
        command, confirm: true,
        timeout_ms: opts && opts.timeout_ms,
        keep_ansi: adbKeepAnsi.value,
      })
      return
    }
    if (code === 'ADB_NOT_ALLOWED' || (e && e.status === 403)) {
      adbErr.value = '需要先持有该设备租约'
      ElMessage.error('需要先持有该设备租约')
      return
    }
    adbErr.value = String((e && e.message) || e)
    ElMessage.error(adbErr.value)
  } finally {
    adbBusy.value = false
  }
}

function onAdbCmdEnter() {
  runDeviceAdbExec({ command: adbCmd.value })
}

async function toggleAdbKeepAnsi(v) {
  adbKeepAnsi.value = !!v
  if (adbCmd.value && adbOut.value) {
    await runDeviceAdbExec({ command: adbCmd.value })
  }
}

async function doDevicePowerBindingAction(row, actionKey) {
  const id = devicePageId.value || (row && row.device_id)
  if (!id || !row) return
  const scope = 'pwr:' + (row.node_id || '') + ':' + (row.power_dev || '') + ':' + (row.channel || '')
  if (actionKey === 'power_cycle') {
    try {
      await ElMessageBox.confirm(
        `确定对 ${row.power_dev} CH${row.channel} 执行定时重启？\n断电保持间隔：${deviceHoldMs.value || 3000} ms`,
        '重启确认',
        { type: 'warning', confirmButtonText: '重启', cancelButtonText: '取消' },
      )
    } catch (e) { return }
  }
  await runDeviceSerialAction(id, actionKey, { scope, hold_ms: deviceHoldMs.value })
}

function openDevicePowerNoteDialog(row) {
  if (!row || !me.value || me.value.role !== 'admin') return
  devicePowerNoteDlg.id = row.id != null ? row.id : null
  devicePowerNoteDlg.node_id = row.node_id || ''
  devicePowerNoteDlg.power_dev = row.power_dev || ''
  devicePowerNoteDlg.channel = row.channel
  devicePowerNoteDlg.note = row.note || ''
  devicePowerNoteDlg.saving = false
  devicePowerNoteDlg.visible = true
}

async function saveDevicePowerNote() {
  if (!me.value || me.value.role !== 'admin') return
  const note = String(devicePowerNoteDlg.note || '').trim()
  if (note.length > 255) {
    ElMessage.warning('备注最长 255 个字符')
    return
  }
  devicePowerNoteDlg.saving = true
  try {
    const payload = {
      node_id: devicePowerNoteDlg.node_id,
      power_dev: devicePowerNoteDlg.power_dev,
      channel: devicePowerNoteDlg.channel,
      note: note || null,
    }
    if (devicePowerNoteDlg.id != null) payload.id = devicePowerNoteDlg.id
    const out = await api('/api/powerres/binding/note', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    const saved = (out && out.binding) ? out.binding.note : (note || null)
    const rows = devicePowerBindings.value || []
    const idx = rows.findIndex((x) =>
      x && x.node_id === devicePowerNoteDlg.node_id
      && x.power_dev === devicePowerNoteDlg.power_dev
      && Number(x.channel) === Number(devicePowerNoteDlg.channel)
    )
    if (idx >= 0) {
      rows[idx] = { ...rows[idx], note: saved }
      devicePowerBindings.value = rows.slice()
    } else {
      await loadDevicePowerBindings()
    }
    devicePowerNoteDlg.visible = false
    ElMessage.success(saved ? '备注已保存' : '备注已清空')
  } catch (e) {
    ElMessage.error(String((e && e.message) || e))
  } finally {
    devicePowerNoteDlg.saving = false
  }
}

async function doDevicePowerUnbind(row) {
  if (!row || !row.node_id) return
  try {
    await ElMessageBox.confirm(
      `确定解绑 ${row.power_dev} CH${row.channel}？`,
      '解绑确认',
      { type: 'warning' },
    )
  } catch (e) { return }
  try {
    await api('/api/powerres/unbind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        node_id: row.node_id,
        power_dev: row.power_dev,
        channel: row.channel,
      }),
    })
    devicePowerAlert.value = `已解绑 ${row.power_dev} CH${row.channel}`
    ElMessage.success('已解绑')
    await loadDeviceCaps()
    await loadDeviceSerial()
    await refreshDevicePowerCard()
  } catch (e) {
    if (e === 'cancel' || (e && e.message === 'cancel')) return
    ElMessage.error(String((e && e.message) || e))
  }
}

function devicePowerCandRowKey(row) {
  if (!row) return ''
  return String(row.power_dev || '') + '::' + String(row.channel)
}

async function doDevicePowerBind(row) {
  const deviceId = devicePageId.value
  const nodeId = String(devicePowerNodeId.value || '').trim()
  if (!deviceId) return
  if (!nodeId) {
    ElMessage.warning('请先选择设备所在节点')
    devicePowerNodePicking.value = true
    return
  }
  if (!row || !row.power_dev || row.channel == null) return
  if (devicePowerBindAtLimit.value) {
    ElMessage.warning(devicePowerBindLimitHint.value || '已绑定 3 路电源，需先解绑后再绑定')
    return
  }
  const endpoint = row.endpoint != null ? String(row.endpoint).trim() : ''
  if (!endpoint) {
    ElMessage.warning('该通道端点缺失，请在 PowerRes 卡片补登记')
    return
  }
  const otherId = prBoundDeviceId(row)
  const otherName = otherId ? (prDeviceName(otherId) || otherId) : ''
  const ch = row.channel
  try {
    if (otherId && otherId !== deviceId) {
      await ElMessageBox.confirm(
        `确定将 ${row.power_dev} CH${ch} 绑定到本设备？\n` +
          `该通道当前绑定的设备（${otherName}）将失去远程控电能力。`,
        '抢绑确认',
        { type: 'warning', confirmButtonText: '仍要绑定', cancelButtonText: '取消' },
      )
    } else {
      await ElMessageBox.confirm(
        `确定将 ${row.power_dev} CH${ch} 绑定到本设备？`,
        '绑定确认',
        { type: 'info', confirmButtonText: '绑定', cancelButtonText: '取消' },
      )
    }
  } catch (e) { return }

  const busyKey = devicePowerCandRowKey(row)
  devicePowerBindBusy.value = busyKey
  try {
    await api('/api/powerres/bind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        node_id: nodeId,
        power_dev: row.power_dev,
        channel: row.channel,
        endpoint,
        device_id: deviceId,
        // slot 省略：后端 _allocate_slot
      }),
    })
    ElMessage.success('已绑定 CH' + ch)
    devicePowerAlert.value = `已绑定 ${row.power_dev} CH${ch}`
    await loadDeviceCaps()
    await loadDeviceSerial()
    await refreshDevicePowerCard()
  } catch (e) {
    if (e === 'cancel' || (e && e.message === 'cancel')) return
    const code = (e && e.code) || ''
    if (code === 'POWERRES_NO_SLOT') {
      ElMessage.error('POWERRES_NO_SLOT: 该设备已达 16 个串口上限')
    } else if (code === 'POWERRES_BIND_OCCUPIED' || (e && e.status === 409)) {
      // 409 message 直接展示（含「已绑定 CHx，请先解绑」）
      ElMessage.error((e && e.apiMessage) || String((e && e.message) || e))
    } else {
      const msg = String((e && e.message) || e)
      ElMessage.error(code ? (code + ': ' + msg) : msg)
    }
  } finally {
    devicePowerBindBusy.value = ''
  }
}

function openDevicePageFromList(row) {
  if (!row || !row.device_id) return
  openPrDevicePage(row.device_id)
}

function prBindingEnabled(row) {
  if (!row) return true
  if (row.enabled === false) return false
  if (row.bound && typeof row.bound === 'object' && row.bound.enabled === false) return false
  return true
}

// ---- 0.54.42b：四态（未注册 / 离线 / 绑定设备已删除 / 正常） --------------

function prBlockedReason(row) {
  if (prVirtualTarget.value(row)) return '已绑定虚拟设备，请在虚拟设备中管理'
  if (!prRowBound(row) && virtualUnknown.value) return '虚拟设备绑定状态待核实'
  const r = row && row.disabled_reason
  if (r === 'unregistered') return '未注册（本机使用中），不可远端操作'
  if (r === 'offline') return '通道离线，动作不可用'
  if (r === 'device_missing') return '绑定设备已删除，请重新绑定'
  if (r === 'device_absent') {
    const err = row && row.error != null ? String(row.error).trim() : ''
    return `电源设备未接（${err || '端口未找到'}），动作不可用`
  }
  return ''
}

function prStateTag(row) {
  const r = row && row.disabled_reason
  if (r === 'unregistered') return { text: '未注册（本机使用中）', type: 'info' }
  if (r === 'offline') return { text: '离线', type: 'info' }
  if (r === 'device_missing') return { text: '绑定设备已删除', type: 'danger' }
  if (r === 'device_absent') return { text: '设备未接', type: 'danger' }
  if (prVirtualTarget.value(row)) return { text: '虚拟设备已绑定', type: 'success' }
  if (!prRowBound(row) && virtualUnknown.value) return { text: '绑定待核实', type: 'warning' }
  if (!prRowBound(row)) return { text: '未绑定', type: 'info' }
  if (prRowLease(row)) return { text: prLeaseText(row), type: 'warning' }
  if (!prBindingEnabled(row)) return { text: '停用', type: 'info' }
  return { text: '已绑定', type: 'success' }
}

// ---- 0.54.44：状态来源标签 + 相对时间 + 刷新能力边界 ----------------------

const PR_SRC_TAGS = {
  confirmed: { text: '确认', type: 'success' },
  observed: { text: '查询', type: 'primary' },
  cached: { text: '缓存', type: 'warning' },
  stale: { text: '失效', type: 'danger' },
  unknown: { text: '未知', type: 'info' },
}

function prStateSrcTag(row) {
  const src = (row && row.state_src) || ''
  return PR_SRC_TAGS[src] || PR_SRC_TAGS.unknown
}

function prStateAgeSec(row) {
  const at = row && row.state_at
  if (at == null || at === '') return null
  const n = Number(at)
  if (!Number.isFinite(n) || n <= 0) return null
  // 时钟漂移防护：hub 时间超前时夹到 0，不出现负值/跳变
  return Math.max(0, Math.floor((prNow.value / 1000) - n))
}

function prStateAgeText(row) {
  const s = prStateAgeSec(row)
  if (s == null) return ''
  if (s < 60) return s + 's 前'
  if (s < 3600) return Math.floor(s / 60) + ' 分钟前'
  if (s < 86400) return Math.floor(s / 3600) + ' 小时前'
  return Math.floor(s / 86400) + ' 天前'
}

/** unknown，或 cached 超过 30 分钟 → 显示「待确认」灰标 */
function prStateStaleMark(row) {
  if (!row) return false
  const src = String(row.state_src || '').toLowerCase()
  if (src === 'unknown') return true
  if (src === 'cached') {
    const s = prStateAgeSec(row)
    return s != null && s > 1800
  }
  return false
}

/** 刷新状态能力边界：仅 relay4 且 registered && online（cmd 驱动本批不支持） */
function prRefreshable(row) {
  if (!row) return false
  return row.driver === 'relay4' && !!row.registered && !row.disabled_reason
}

function prRefreshDisabledReason(row) {
  if (!row) return '未知通道'
  if (row.driver !== 'relay4') {
    return '该通道驱动为 ' + (row.driver || '未知') + '，本批不支持刷新（仅 relay4）'
  }
  if (!row.registered) return '通道未注册（本机使用中），不可刷新'
  if (row.disabled_reason === 'offline') return '通道离线，不可刷新'
  if (row.disabled_reason === 'device_missing') return '绑定设备已删除，不可刷新'
  if (row.disabled_reason) return '通道不可用（' + row.disabled_reason + '）'
  return ''
}

const prHasRefreshable = computed(() =>
  (prItems.value || []).some((r) => prRefreshable(r)))

// ---- 0.54.42：通道租约（三态：未绑定 / 已绑定 / 租借中） ----------------

function prRowLease(row) {
  return (row && row.lease && row.lease.holder) ? row.lease : null
}

function prLeaseIsMine(lease) {
  return !!(lease && me.value && lease.holder === 'web:' + me.value.email)
}

function prLeaseRemainingSec(lease) {
  if (!lease || !lease.expire_at) return null
  let t = Date.parse(lease.expire_at)
  if (Number.isNaN(t)) return null
  return Math.max(0, Math.round((t - Date.now()) / 1000))
}

function prLeaseText(row) {
  const lease = prRowLease(row)
  if (!lease) return ''
  const remain = prLeaseRemainingSec(lease)
  return (prLeaseIsMine(lease) ? '我租用' : '租借中 ' + lease.holder)
    + (remain != null ? ' · 剩 ' + remain + 's' : '')
}

/** 已绑定通道点击开/关/重启前自动 acquire 300s 租约；他人持有 → 可填原因 force 抢租 */
async function prEnsureLease(row) {
  if (!prRowBound(row) || !prBindingEnabled(row) || !prNodeId.value) return
  const base = {
    node_id: prNodeId.value,
    power_dev: row.power_dev,
    channel: row.channel,
    ttl_sec: 300,
  }
  const call = (b) => api('/api/powerres/lease/acquire', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(b),
  })
  try {
    await call(base)
    prKickRefresh() // 0.54.43：租约变更立即刷新
  } catch (e) {
    if (!e || e.code !== 'POWERRES_LEASE_HELD') throw e
    const holder = (e.detail && e.detail.holder) || '他人'
    let reason = ''
    try {
      const r = await ElMessageBox.prompt(
        '通道正被 ' + holder + ' 租用。要强制接管请填写原因（必填）：',
        '强制操作',
        { inputValidator: (v) => (v && v.trim() ? true : '原因必填'), type: 'warning' },
      )
      reason = String(r.value || '').trim()
    } catch (c) {
      throw e
    }
    await call({ ...base, force: true, reason })
  }
}

/** PT7a：管理员通道级动作（未绑定也可直控；已绑定受 enabled 闸）
 * 0.54.44：opts.refresh=true → power_query 标记为「刷新状态」（审计 powerres_state_refresh）；
 *          opts.quiet=true → 整台刷新时抑制逐通道 toast 与逐通道 reload。
 */
async function runPrChannelAction(row, actionKey, opts) {
  if (!row || !prNodeId.value) return
  if (prBlockedReason(row)) {
    ElMessage.warning(prBlockedReason(row))
    return
  }
  if (!prBindingEnabled(row)) {
    ElMessage.warning('该通道已停用')
    return
  }
  const k = prRowKey(row)
  if (prActionBusy[k]) return
  const holdMs = prGetHoldMs(row)
  const quiet = !!(opts && opts.quiet)
  const refresh = !!(opts && opts.refresh)
  // 0.54.42：已绑定通道先自动 acquire 租约（未绑定不发 lease）
  // 0.54.44（P1-6）：power_query 只读刷新，豁免租约（不 acquire）
  if (actionKey !== 'power_query') await prEnsureLease(row)
  const body = {
    node_id: prNodeId.value,
    power_dev: row.power_dev,
    channel: row.channel,
    action: actionKey,
  }
  if (actionKey === 'power_cycle') body.hold_ms = holdMs
  if (refresh) body.refresh = true
  prActionBusy[k] = true
  prActionFail[k] = null
  try {
    const out = await api('/api/powerres/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    if (out && (out.result === 'fail' || out.result === 'failed')) {
      const phase = out.phase || ''
      const code = out.error_code || out.code || ''
      const msg = out.error || out.message || '动作失败'
      prActionFail[k] = { phase, code, message: msg }
      let tip = (code ? code + ': ' : '') + msg
      if (phase === 'power_off') tip = '关机指令失败，设备可能仍通电。' + tip
      if (phase === 'power_on') tip = '重启中途失败：设备可能处于断电；请立即点「补偿开」。' + tip
      ElMessage.error(tip)
      return
    }
    if (!quiet) {
      if (actionKey === 'power_query') {
        const st = (out && out.state) || '—'
        ElMessage.success(refresh ? ('状态已刷新：' + st) : ('当前状态：' + st))
      } else {
        ElMessage.success(
          actionKey === 'power_on' ? '已开'
            : actionKey === 'power_off' ? '已关'
              : actionKey === 'power_cycle' ? ('已重启（间隔 ' + holdMs + ' ms）')
                : '动作成功',
        )
      }
      await loadPowerResInventory({ skipLoading: true })
      prKickRefresh() // 0.54.43：动作后立即刷新（overview + 跨节点缓存）
    }
  } catch (e) {
    if (e === 'cancel' || (e && e.message === 'cancel')) return
    const code = (e && e.code) || ''
    let tip = String((e && e.message) || e)
    if (code === 'POWERRES_BUSY' || code === 'SERIAL_BUSY') {
      const holder = e.detail && (e.detail.holder || e.detail.held_by)
      tip = holder
        ? ('通道被 ' + holder + ' 占用')
        : ((code === 'POWERRES_BUSY' ? 'POWERRES_BUSY：' : 'SERIAL_BUSY：') + tip)
    } else if (code === 'POWERRES_NO_ENDPOINT') {
      tip = '端点缺失，请检查 hub 上报'
    } else if (code === 'POWER_DISABLED') {
      tip = '该通道已停用'
    } else if (code === 'POWERRES_LEASE_HELD') {
      const holder = (e.detail && e.detail.holder) || '他人'
      tip = '通道被 ' + holder + ' 租用，请稍后再试或强制接管'
    } else if (code === 'CONFIRM_REQUIRED') {
      tip = '需要确认'
    }
    prActionFail[k] = { phase: '', code, message: tip }
    ElMessage.error(tip)
  } finally {
    prActionBusy[k] = false
  }
}

async function runPrSerialAction(row, actionKey, opts) {
  const deviceId = prBoundDeviceId(row)
  if (!deviceId) {
    ElMessage.warning('请先绑定目标设备')
    return
  }
  if (!prBindingEnabled(row)) {
    ElMessage.warning('该通道已停用')
    return
  }
  const k = prRowKey(row)
  if (prActionBusy[k]) return
  const holdMs = prGetHoldMs(row)
  const body = {
    slot: prBoundSlot(row),
    action_key: actionKey,
    wait_ms: 3000,
    dry_run: false,
  }
  if (actionKey === 'power_off' || actionKey === 'power_cycle') {
    body.confirm = true
  }
  if (actionKey === 'power_cycle') body.hold_ms = holdMs
  prActionBusy[k] = true
  prActionFail[k] = null
  try {
    const out = await api('/api/devices/' + encodeURIComponent(deviceId) + '/serial/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    if (out && out.result === 'fail') {
      const phase = out.phase || ''
      const code = out.error_code || out.code || ''
      const msg = out.error || out.message || '动作失败'
      prActionFail[k] = { phase, code, message: msg }
      let tip = (code ? code + ': ' : '') + msg
      if (phase === 'power_off') tip = '关机指令失败，设备可能仍通电。' + tip
      if (phase === 'power_on') tip = '重启中途失败：设备可能处于断电；请立即点「补偿开」。' + tip
      ElMessage.error(tip)
      return
    }
    ElMessage.success(
      actionKey === 'power_on' ? '已开'
        : actionKey === 'power_off' ? '已关'
          : actionKey === 'power_cycle' ? ('已重启（间隔 ' + holdMs + ' ms）')
            : '动作成功',
    )
    // 刷新该行状态：重拉 inventory；顺带读串口能力（状态/holder）
    try {
      await api('/api/devices/' + encodeURIComponent(deviceId) + '/serial')
    } catch (e) { /* 可选刷新，忽略 */ }
    await loadPowerResInventory({ skipLoading: true })
    prKickRefresh() // 0.54.43：动作后立即刷新（overview + 跨节点缓存）
  } catch (e) {
    if (e === 'cancel' || (e && e.message === 'cancel')) return
    const code = (e && e.code) || ''
    let tip = String((e && e.message) || e)
    if (code === 'SERIAL_BUSY' || code === 'POWERRES_BUSY') {
      const holder = e.detail && (e.detail.holder || e.detail.held_by)
      tip = holder
        ? ('通道被 ' + holder + ' 占用')
        : ((code === 'POWERRES_BUSY' ? 'POWERRES_BUSY：' : 'SERIAL_BUSY：') + tip)
    } else if (code === 'POWERRES_NO_ENDPOINT') {
      tip = '端点缺失，请检查 hub 上报'
    } else if (code === 'POWER_DISABLED') {
      tip = '该通道已停用'
    } else if (code === 'CONFIRM_REQUIRED') {
      tip = '需要确认'
    }
    prActionFail[k] = { phase: '', code, message: tip }
    ElMessage.error(tip)
  } finally {
    prActionBusy[k] = false
  }
}

/** admin → 通道级；非 admin → 设备级（需绑定+租约） */
async function runPrPowerAction(row, actionKey) {
  if (prIsAdmin()) {
    await runPrChannelAction(row, actionKey)
  } else {
    await runPrSerialAction(row, actionKey)
  }
}

async function doPrPowerOn(row) {
  await runPrPowerAction(row, 'power_on')
}

async function doPrPowerOff(row) {
  const target = prRowBound(row)
    ? prBoundTargetText(row)
    : ((row && row.power_dev ? row.power_dev : '') + ' CH' + (row && row.channel))
  try {
    await ElMessageBox.confirm(
      `确定关闭 ${target} 电源？`,
      '关机确认',
      { type: 'warning', confirmButtonText: '关机', cancelButtonText: '取消' },
    )
  } catch (e) {
    return
  }
  await runPrPowerAction(row, 'power_off')
}

/** PT8-tres：el-switch 切换；on→power_off / off→power_on；不乐观更新，靠返回 state */
async function onPrPowerSwitch(row, wantedOn) {
  if (!row || !prSwitchKnown(row)) return
  const curOn = prSwitchOn(row)
  if (wantedOn === curOn) return
  if (wantedOn) {
    await doPrPowerOn(row)
  } else {
    await doPrPowerOff(row)
  }
}

async function doPrPowerCycle(row) {
  if (!prIsAdmin() && !prRowBound(row)) return
  const hold = prGetHoldMs(row)
  const target = prRowBound(row)
    ? prBoundTargetText(row)
    : ((row && row.power_dev ? row.power_dev : '') + ' CH' + (row && row.channel))
  try {
    await ElMessageBox.confirm(
      `确定对 ${target} 执行定时重启？\n断电保持间隔：${hold} ms`,
      '重启确认',
      { type: 'warning', confirmButtonText: '重启', cancelButtonText: '取消' },
    )
  } catch (e) {
    return
  }
  await runPrPowerAction(row, 'power_cycle')
}

async function doPrCompensateOn(row) {
  await runPrPowerAction(row, 'power_on')
}

async function doPrPowerQuery(row) {
  if (!prIsAdmin()) return
  await runPrChannelAction(row, 'power_query')
}

/** 0.54.44：单通道「刷新状态」（relay4 且 registered && online 才可用） */
async function doPrRefreshState(row) {
  if (!prIsAdmin()) return
  if (!prRefreshable(row)) {
    ElMessage.warning(prRefreshDisabledReason(row) || '该通道暂不支持刷新')
    return
  }
  await runPrChannelAction(row, 'power_query', { refresh: true })
}

/** 0.54.44：整台（当前节点全部可刷新通道）「刷新状态」 */
async function doPrRefreshAll() {
  if (!prIsAdmin() || !prNodeId.value) return
  const rows = (prItems.value || []).filter((r) => prRefreshable(r))
  if (!rows.length) {
    ElMessage.warning('当前节点没有可刷新的通道（需 relay4 且已注册在线）')
    return
  }
  let fail = 0
  for (const row of rows) {
    await runPrChannelAction(row, 'power_query', { refresh: true, quiet: true })
    if (prActionFail[prRowKey(row)]) fail += 1
  }
  await loadPowerResInventory({ skipLoading: true })
  prKickRefresh()
  if (fail) {
    ElMessage.warning('已刷新，' + fail + ' 个通道失败')
  } else {
    ElMessage.success('已刷新 ' + rows.length + ' 个通道状态')
  }
}

/** PT：通道级重启测试（admin）——间隔 / 次数 / 起停 */
function openPrRebootDlg(row) {
  if (!prIsAdmin() || !row) return
  if (prBlockedReason(row)) {
    ElMessage.warning(prBlockedReason(row))
    return
  }
  if (!prBindingEnabled(row)) {
    ElMessage.warning('该通道已停用')
    return
  }
  prRebootDlg.row = row
  prRebootDlg.power_dev = row.power_dev || ''
  prRebootDlg.channel = row.channel
  prRebootDlg.node_id = prNodeId.value
  prRebootDlg.hold_ms = prGetHoldMs(row)
  prRebootDlg.interval_s = 30
  prRebootDlg.repeat = 20
  prRebootDlg.status = null
  prRebootDlg.visible = true
  // 打开即读取一次当前状态：单例 runner 可能已在别处运行
  api('/api/powerres/reboot-test/status')
    .then((st) => {
      prRebootDlg.status = st
      if (st && st.running) startPrRebootPoll()
    })
    .catch(() => {})
}

function closePrRebootDlg() {
  prRebootDlg.visible = false
  stopPrRebootPoll()
}

async function startPrRebootTest() {
  const row = prRebootDlg.row
  if (!row || !prRebootDlg.node_id) return
  const repeat = Number(prRebootDlg.repeat) || 0
  const interval = Number(prRebootDlg.interval_s) || 0
  if (repeat < 1 || interval < 1) {
    ElMessage.warning('间隔与次数需 ≥ 1')
    return
  }
  let confirm = false
  if (repeat > 100) {
    try {
      await ElMessageBox.confirm(
        `次数 ${repeat} 超过 100，将连续多轮断电重启，确认开始？`,
        '重启测试确认',
        { type: 'warning', confirmButtonText: '开始', cancelButtonText: '取消' },
      )
    } catch (e) {
      return
    }
    confirm = true
  }
  prRebootDlg.starting = true
  try {
    const out = await api('/api/powerres/reboot-test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        node_id: prRebootDlg.node_id,
        power_dev: row.power_dev,
        channel: row.channel,
        interval_s: interval,
        repeat,
        hold_ms: prRebootDlg.hold_ms,
        confirm,
      }),
    })
    prRebootDlg.status = out
    startPrRebootPoll()
    prKickRefresh() // 0.54.43：启动后立即刷新
    ElMessage.success('重启测试已启动')
  } catch (e) {
    if (e && e.code === 'FLOW_BUSY') {
      const st = e.detail && e.detail.status
      if (st) prRebootDlg.status = st
      ElMessage.error('已有重启测试在运行')
    } else if (e && e.code === 'TOO_LONG') {
      ElMessage.error('预计耗时超过 1 小时，请减少次数或间隔')
    } else if (e && e.code === 'NEED_CONFIRM') {
      ElMessage.error('次数超过 100，需二次确认')
    } else {
      ElMessage.error(String((e && (e.apiMessage || e.message)) || e))
    }
  } finally {
    prRebootDlg.starting = false
  }
}

async function stopPrRebootTest() {
  prRebootDlg.stopping = true
  try {
    const out = await api('/api/powerres/reboot-test/stop', { method: 'POST' })
    prRebootDlg.status = out
    if (out && !out.running) stopPrRebootPoll()
    prKickRefresh() // 0.54.43：停止后立即刷新
  } catch (e) {
    ElMessage.error(String((e && (e.apiMessage || e.message)) || e))
  } finally {
    prRebootDlg.stopping = false
  }
}

async function enterPowerRes() {
  if (!(devices.value || []).length) loadDevices()
  await loadPowerResOverview()
}

async function loadPowerResOverview() {
  await refreshVirtualBindings(true)
  prError.value = ''
  prUnsupported.value = false
  prLoading.value = true
  try {
    const raw = await api('/api/powerres/overview')
    const nodes = (raw && Array.isArray(raw.nodes)) ? raw.nodes : []
    prNodes.value = nodes
    if (prNodeId.value && !nodes.some((n) => n.node_id === prNodeId.value)) {
      prNodeId.value = ''
      prItems.value = []
    }
    if (!prNodeId.value && nodes.length) {
      prNodeId.value = nodes[0].node_id
    }
    if (prNodeId.value) {
      await loadPowerResInventory({ skipLoading: true })
    } else {
      prItems.value = []
    }
    await loadPowerResAllInventories()
  } catch (e) {
    prNodes.value = []
    prItems.value = []
    prAllItems.value = []
    if (prIsUnsupportedStatus(e && e.status)) {
      prUnsupported.value = true
      prError.value = ''
    } else {
      prError.value = String(e.message || e)
      ElMessage.error('PowerRes：' + prError.value)
    }
  } finally {
    prLoading.value = false
  }
}

async function loadPowerResInventory(opts) {
  const skipLoading = opts && opts.skipLoading
  prError.value = ''
  if (prUnsupported.value) return
  if (!prNodeId.value) {
    prItems.value = []
    return
  }
  if (!skipLoading) prLoading.value = true
  try {
    const raw = await api('/api/powerres/inventory?node_id=' + encodeURIComponent(prNodeId.value))
    prRev.value = (raw && typeof raw.rev === 'number') ? raw.rev : 0
    prItems.value = prNormalizeInventory(raw)
    // 0.54.46：全量加载即登记该节点游标
    prIncrCursors.set(prNodeId.value, prRev.value || 0)
  } catch (e) {
    prItems.value = []
    if (prIsUnsupportedStatus(e && e.status)) {
      prUnsupported.value = true
      prError.value = ''
    } else {
      prError.value = String(e.message || e)
      ElMessage.error('PowerRes：' + prError.value)
    }
  } finally {
    if (!skipLoading) prLoading.value = false
  }
}

function onPrNodeChange() {
  loadPowerResInventory()
}

function refreshPowerRes() {
  loadPowerResOverview()
}

// ---------------- 0.54.43：PowerRes 视图实时化 ----------------
// 5s 静默轮询（页面激活 + 窗口可见才发请求）；连续 3 次失败退避到 15s，恢复后回 5s。
// 静默刷新：不设 prLoading、不弹 toast、不碰 prPoolNodeFilter / prSelectedKey / prDevSearch 等 UI 状态。
let prPollTimer = null
let prAgeTimer = null
let prPollIntervalMs = 5000
let prPollFailCount = 0
let prSilentBusy = false
const prPollLastFail = ref(false)
const prLeasesLoaded = ref(false)   // 若某处已独立加载租约列表，轮询时同步保活
const prNodeLeases = ref([])

/** PowerRes 卡片是否处于激活可见状态 */
function prPageActive() {
  return active.value === 'ctrlres' && ctrlresCard.value === 'powerres' && !prUnsupported.value
}

/** 0.54.44：原地 patch 通道表——只更新变化行、增删差异行，保留数组引用避免整表重建。 */
function prPatchItems(next) {
  const list = prItems.value
  const byKey = new Map()
  for (const it of list) byKey.set(prRowKey(it), it)
  const seen = new Set()
  for (const nr of next || []) {
    const k = prRowKey(nr)
    seen.add(k)
    const cur = byKey.get(k)
    if (cur) {
      Object.assign(cur, nr)
    } else {
      list.push(nr)
    }
  }
  for (let i = list.length - 1; i >= 0; i--) {
    if (!seen.has(prRowKey(list[i]))) list.splice(i, 1)
  }
}

async function prSilentRefresh() {
  if (!prPageActive() || prSilentBusy) return
  prSilentBusy = true
  refreshVirtualBindings()
  let ok = true
  try {
    // ① overview（节点视图 + 下拉数据源）
    const raw = await api('/api/powerres/overview')
    const nodes = (raw && Array.isArray(raw.nodes)) ? raw.nodes : []
    prNodes.value = nodes
    if (prNodeId.value && !nodes.some((n) => n.node_id === prNodeId.value)) {
      prNodeId.value = nodes.length ? nodes[0].node_id : ''
    }
    if (!prNodeId.value && nodes.length) prNodeId.value = nodes[0].node_id
    // ② 当前节点通道表
    if (prNodeId.value) {
      const inv = await api('/api/powerres/inventory?node_id=' + encodeURIComponent(prNodeId.value))
      prRev.value = (inv && typeof inv.rev === 'number') ? inv.rev : 0
      // 0.54.44：只 patch 变化行，避免整表重建（保留行对象/选中/筛选口径）
      prPatchItems(prNormalizeInventory(inv))
      // 0.54.46：全量加载登记游标
      prIncrCursors.set(prNodeId.value, prRev.value || 0)
    } else {
      prItems.value = []
    }
    // ③ 资源视图跨节点缓存（不设 loading）
    await loadPowerResAllInventories()
    // ④ 若已独立加载过租约列表，同步保活；失败不阻断主数据
    if (prLeasesLoaded.value && prNodeId.value) {
      try {
        prNodeLeases.value = await api('/api/powerres/leases?node_id=' + encodeURIComponent(prNodeId.value))
      } catch (e) { /* 忽略 */ }
    }
  } catch (e) {
    if (prIsUnsupportedStatus(e && e.status)) {
      prUnsupported.value = true
      stopPrPoll()
    } else {
      ok = false
    }
  } finally {
    prSilentBusy = false
  }
  // 失败计数与退避（成功即复位）
  if (ok) {
    prPollFailCount = 0
    prPollLastFail.value = false
    prPollIntervalMs = 5000
  } else {
    prPollFailCount += 1
    prPollLastFail.value = true
    if (prPollFailCount >= 3) prPollIntervalMs = 15000
  }
  // 间隔可能变化：重建定时器
  if (prPollTimer) {
    clearInterval(prPollTimer)
    prPollTimer = setInterval(prPollTick, prPollIntervalMs)
  }
}

function prPollTick() {
  if (document.visibilityState !== 'visible' || !prPageActive()) return
  prSilentRefresh()
}

function startPrPoll() {
  if (prPollTimer) return
  // 0.54.46：增量开关开启且未回退 → 10s /changes 轮询；否则 5s 全量
  const interval = (powresIncrementalEnabled() && !prIncrFallback) ? 10000 : prPollIntervalMs
  prPollTimer = setInterval(
    (powresIncrementalEnabled() && !prIncrFallback) ? prIncrTick : prPollTick,
    interval,
  )
  if (!prAgeTimer) {
    prAgeTimer = setInterval(() => { prNow.value = Date.now() }, 1000)
  }
}

function stopPrPoll() {
  if (prPollTimer) {
    clearInterval(prPollTimer)
    prPollTimer = null
  }
  if (prAgeTimer) {
    clearInterval(prAgeTimer)
    prAgeTimer = null
  }
}

/** 动作成功后立即静默刷新（不等轮询） */
function prKickRefresh() {
  if (!prPageActive()) return
  if (powresIncrementalEnabled() && !prIncrFallback) {
    prIncrRefresh()
  } else {
    prSilentRefresh()
  }
}

// ---------------- COMRes 5s 静默轮询（页面激活 + 可见 + 原地 diff） ----------------
// 静默刷新只写数据数组：不设 comresLoading、不弹 toast、不清空列表、不碰筛选/选中/详情/表单。
const COMRES_POLL_INTERVAL_MS = 5000
const COMRES_POLL_FAIL_THRESHOLD = 3
const COMRES_POLL_BACKOFF_MS = 15000
let comresPollTimer = null
let comresPollIntervalMs = COMRES_POLL_INTERVAL_MS
let comresPollFailCount = 0
let comresSilentBusy = false
let comresLastKickMs = 0

/** COMRes 卡片是否处于激活可见状态 */
function comresPageActive() {
  return !!me.value && active.value === 'ctrlres' && ctrlresCard.value === 'comres'
}

/** 稳定键：node_id + com_key/endpoint + slot/com，保证原地 diff 命中同一行 */
function comresRowKey(r) {
  if (!r) return ''
  const nid = String(r.node_id || '')
  const ck = String(r.com_key || r.endpoint || '')
  const slot = r.slot != null ? String(r.slot) : ''
  const com = String(r.com || r.com_name || '')
  return nid + '|' + ck + '|' + slot + '|' + com
}

/** 原地 patch：只更新变化行、增删差异行，保留行对象与数组引用 */
function comresPatchRows(target, next, keyOf) {
  const list = target.value || []
  const byKey = new Map()
  for (const it of list) {
    const k = keyOf(it)
    if (k) byKey.set(k, it)
  }
  const seen = new Set()
  for (const row of (next || [])) {
    const k = keyOf(row)
    if (!k) continue
    seen.add(k)
    const cur = byKey.get(k)
    if (cur) {
      if (JSON.stringify(cur) !== JSON.stringify(row)) Object.assign(cur, row)
    } else {
      list.push(row)
    }
  }
  for (let i = list.length - 1; i >= 0; i--) {
    if (!seen.has(keyOf(list[i]))) list.splice(i, 1)
  }
}

function comresPatchResources(r) {
  const data = r || {}
  comresPatchRows(comresAllocated, data.allocated, comresRowKey)
  comresPatchRows(comresBound, data.bound, comresRowKey)
  comresPatchRows(comresPool, data.pool, comresRowKey)
  comresPatchRows(comresInactive, data.inactive, comresRowKey)
  const rs = data.reach_summary || {}
  const total = Number(rs.total) || 0
  const ok = Number(rs.ok) || 0
  const fail = Number(rs.fail) || 0
  const prev = comresReachSummary.value || {}
  if (prev.total !== total || prev.ok !== ok || prev.fail !== fail) {
    comresReachSummary.value = { total, ok, fail }
  }
}

function comresPatchNodes(nodes) {
  comresPatchRows(wlNodes, nodes, (n) => String((n && n.node_id) || ''))
}

async function comresSilentRefresh(tab = comresTab.value) {
  if (!comresPageActive() || comresSilentBusy) return
  comresSilentBusy = true
  refreshVirtualBindings()
  let ok = true
  try {
    if (tab === 'nodes') {
      // 节点页的在线口数/占用标签取自资源池数据：两个接口必须一起静默拉
      const [nodes, res] = await Promise.all([
        api('/api/wirelog/nodes'),
        api('/api/comres/resources'),
      ])
      comresPatchNodes(nodes)
      comresPatchResources(res)
    } else if (tab === 'pool') {
      comresPatchResources(await api('/api/comres/resources'))
    }
    // bundles 等 tab 不轮询列表，仅维持成功计数
  } catch (e) {
    ok = false
  } finally {
    comresSilentBusy = false
  }
  if (ok) {
    comresPollFailCount = 0
    comresPollIntervalMs = COMRES_POLL_INTERVAL_MS
  } else {
    comresPollFailCount += 1
    if (comresPollFailCount >= COMRES_POLL_FAIL_THRESHOLD) {
      comresPollIntervalMs = COMRES_POLL_BACKOFF_MS
    }
  }
  if (comresPollTimer) {
    clearInterval(comresPollTimer)
    comresPollTimer = setInterval(comresPollTick, comresPollIntervalMs)
  }
}

function comresPollTick() {
  if (document.visibilityState !== 'visible' || !comresPageActive()) return
  comresSilentRefresh()
}

function startComresPoll() {
  if (comresPollTimer) return
  comresPollTimer = setInterval(comresPollTick, comresPollIntervalMs)
}

function stopComresPoll() {
  if (comresPollTimer) {
    clearInterval(comresPollTimer)
    comresPollTimer = null
  }
}

/** 进页/回前台立即静默一次；1s 内合并重复 kick，避免与 timer/visibility 双打 */
function kickComresRefresh() {
  if (document.visibilityState !== 'visible' || !comresPageActive()) return
  const now = Date.now()
  if (now - comresLastKickMs < 1000) return
  comresLastKickMs = now
  comresSilentRefresh()
}

// ---------------- 0.54.46：增量消费（/changes 10s 轮询） ----------------
// 开关：localStorage.powresIncremental==='1' 或 URL ?powres_incr=1；默认关，
// 关闭时行为与 0.54.44 完全一致（5s 全量轮询）。开启后 PowerRes 激活且可见时
// 每 10s 拉 GET /changes，页面隐藏暂停；切节点/切页/动作/绑定/租约成功后立即拉一次。

/** 每节点游标 Map<node_id, rev>（rev = /inventory 的 rev 或 /changes 的 max_rev） */
const prIncrCursors = new Map()
let prIncrBusy = false
let prIncrFailCount = 0
let prIncrFallback = false   // 连续 3 次失败 → 回退 5s 全量轮询

function powresIncrementalEnabled() {
  try {
    if (window.localStorage.getItem('powresIncremental') === '1') return true
  } catch (e) { /* ignore */ }
  try {
    return new URLSearchParams(window.location.search).get('powres_incr') === '1'
  } catch (e) {
    return false
  }
}

/** 跨节点行键（prAllItems 用；prItems 单节点沿用 prRowKey） */
function prRowKeyWithNode(row) {
  if (!row) return ''
  return String(row.node_id || '') + '|' + String(row.power_dev || '') + '|' + String(row.channel)
}

/** 全量加载当前节点并登记游标（首次进入 / truncated 回退） */
async function prIncrFullReload(nid) {
  await loadPowerResInventory({ skipLoading: true })
  prIncrCursors.set(nid, prRev.value || 0)
  await loadPowerResAllInventories()
}

/** 增量 patch：只增改/删指定键的行，不重建整表（保留筛选/选中/搜索/滚动） */
function prIncrApplyChanges(nid, channels, removed) {
  const rmKeys = new Set((removed || []).map((r) => prRowKey(r)))
  // ① prItems（仅当前节点）
  if (prNodeId.value === nid) {
    const list = prItems.value
    for (let i = list.length - 1; i >= 0; i--) {
      if (rmKeys.has(prRowKey(list[i]))) list.splice(i, 1)
    }
    const byKey = new Map(list.map((it) => [prRowKey(it), it]))
    for (const nr of channels || []) {
      const row = { ...nr, node_id: nr.node_id || nid }
      const cur = byKey.get(prRowKey(row))
      if (cur) Object.assign(cur, row)
      else list.push(row)
    }
  }
  // ② prAllItems（跨节点缓存）
  const all = prAllItems.value
  const chKeys = new Set((channels || []).map((r) => prRowKeyWithNode({ ...r, node_id: nid })))
  const rmAllKeys = new Set((removed || []).map((r) => prRowKeyWithNode(r)))
  for (let i = all.length - 1; i >= 0; i--) {
    const k = prRowKeyWithNode(all[i])
    if (rmAllKeys.has(k) || chKeys.has(k)) all.splice(i, 1)
  }
  for (const nr of channels || []) {
    all.push({ ...nr, node_id: nr.node_id || nid })
  }
}

/** 单节点增量拉取；返回 true=有推进。失败抛异常由调用方计数 */
async function prIncrPull(nid) {
  if (!nid || prUnsupported.value) return false
  if (prIncrCursors.get(nid) == null) {
    // 首次进入该节点：全量 inventory 并取 rev 作游标（不用 since=0，避免多余 truncated）
    await prIncrFullReload(nid)
    return true
  }
  const since = prIncrCursors.get(nid)
  const raw = await api(
    '/api/powerres/changes?node_id=' + encodeURIComponent(nid) + '&since=' + since
  )
  if (!raw || typeof raw.max_rev !== 'number') {
    throw new Error('bad /changes payload')
  }
  if (raw.truncated || raw.max_rev < since) {
    // 游标落后/被裁剪 → 该节点回退全量并重置游标
    prIncrCursors.set(nid, raw.max_rev)
    await prIncrFullReload(nid)
    return true
  }
  prIncrApplyChanges(nid, raw.channels || [], raw.removed || [])
  prIncrCursors.set(nid, raw.max_rev)
  // 租约列表若已独立加载过，顺带保活（失败不阻断）
  if (prLeasesLoaded.value) {
    try {
      prNodeLeases.value = await api('/api/powerres/leases?node_id=' + encodeURIComponent(nid))
    } catch (e) { /* ignore */ }
  }
  return true
}

async function prIncrRefresh() {
  if (prIncrBusy || !prPageActive()) return
  prIncrBusy = true
  refreshVirtualBindings()
  let ok = true
  try {
    const nid = prNodeId.value
    if (nid) await prIncrPull(nid)
  } catch (e) {
    if (prIsUnsupportedStatus(e && e.status)) {
      prUnsupported.value = true
      stopPrPoll()
    }
    ok = false
  } finally {
    prIncrBusy = false
  }
  if (ok) {
    prIncrFailCount = 0
  } else {
    prIncrFailCount += 1
    if (prIncrFailCount >= 3) prIncrFallbackToFull()
  }
}

/** 兜底：连续 3 次失败自动回退 5s 全量轮询并顶部提示 */
function prIncrFallbackToFull() {
  prIncrFallback = true
  prIncrFailCount = 0
  ElMessage.warning('增量同步异常，已回退全量')
  if (prPollTimer) {
    clearInterval(prPollTimer)
    prPollTimer = null
  }
  startPrPoll()
  prSilentRefresh()
}

function prIncrTick() {
  if (document.visibilityState !== 'visible' || !prPageActive()) return
  prIncrRefresh()
}

// 进入/离开 PowerRes 卡片：启停轮询；进入时立刻刷一次
watch(() => prPageActive(), (v) => {
  if (v) {
    startPrPoll()
    prKickRefresh()
  } else {
    stopPrPoll()
  }
})

async function loadPrBindPowerCounts() {
  const nid = prNodeId.value
  if (!nid || prUnsupported.value) {
    prBindPowerCounts.value = {}
    return
  }
  prBindDlg.bindingsLoading = true
  try {
    prBindPowerCounts.value = await api('/api/powerres/binding-counts')
  } catch (e) {
    prBindPowerCounts.value = {}
    if (prIsUnsupportedStatus(e && e.status)) {
      prUnsupported.value = true
      return
    }
    // 已绑数仅展示用：失败不阻断绑定对话框
  } finally {
    prBindDlg.bindingsLoading = false
  }
}

function openPrBind(row) {
  if (!row) return
  // 0.54.42b：只允许「在线且已注册」的通道发起绑定
  if (prBlockedReason(row)) {
    ElMessage.warning('无法绑定：' + prBlockedReason(row))
    return
  }
  if (row.registered === false) {
    ElMessage.warning('无法绑定：通道未注册（本机使用中）')
    return
  }
  if (row.online === false) {
    ElMessage.warning('无法绑定：通道离线')
    return
  }
  prBindDlg.originalDeviceId = prBoundDeviceId(row)
  prBindDlg.power_dev = row.power_dev || ''
  prBindDlg.name = row.name || ''
  prBindDlg.com = row.com || ''
  prBindDlg.location = row.location || ''
  prBindDlg.driver = row.driver || ''
  prBindDlg.channel = row.channel
  prBindDlg.endpoint = row.endpoint || ''
  prBindDlg.device_id = ''
  prBindDlg.label = ''
  prBindDlg.slot = ''
  prBindDlg.modelFilter = ''
  prBindDlg.keyword = ''
  prBindDlg.busy = false
  prBindDlg.visible = true
  if (!(devices.value || []).length) loadDevices()
  loadPrBindPowerCounts()
}

watch(prNodeId, () => {
  if (prBindDlg.visible) loadPrBindPowerCounts()
})

// 切换节点筛选 chip 时清空选中，避免总览与详情不一致
watch(prPoolNodeFilter, () => {
  prSelectedKey.value = ''
})

async function submitPrBind() {
  if (!prNodeId.value) {
    ElMessage.warning('请先选择节点')
    return
  }
  if (!prBindDlg.device_id) {
    ElMessage.warning('请选择目标被测设备')
    return
  }
  if (!prBindDlg.endpoint) {
    ElMessage.warning('该通道无 endpoint，无法绑定')
    return
  }
  const body = {
    node_id: prNodeId.value,
    device_id: prBindDlg.device_id,
    power_dev: prBindDlg.power_dev,
    channel: prBindDlg.channel,
    endpoint: prBindDlg.endpoint,
  }
  if (prBindDlg.label && String(prBindDlg.label).trim()) {
    body.label = String(prBindDlg.label).trim()
  }
  if (prBindDlg.com) body.com = prBindDlg.com
  const slotRaw = prBindDlg.slot
  if (slotRaw !== '' && slotRaw != null) {
    const n = Number(slotRaw)
    if (!Number.isInteger(n) || n < 1 || n > PR_SLOT_MAX) {
      ElMessage.warning('slot 须为 1..' + PR_SLOT_MAX + ' 的整数，或留空自动分配')
      return
    }
    body.slot = n
  }
  prBindDlg.busy = true
  try {
    await api('/api/powerres/bind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    ElMessage.success('绑定成功')
    prBindDlg.visible = false
    await loadPowerResOverview()
  } catch (e) {
    if (prIsUnsupportedStatus(e && e.status)) {
      prUnsupported.value = true
      prBindDlg.visible = false
      return
    }
    const code = (e && e.code) || ''
    const msg = String((e && e.message) || e)
    ElMessage.error(code ? (code + ': ' + msg) : msg)
  } finally {
    prBindDlg.busy = false
  }
}

async function doPrUnbind(row) {
  if (!row || !prNodeId.value) return
  try {
    await ElMessageBox.confirm(
      `确定解绑 ${row.power_dev} CH${row.channel}？` +
        (prRowBound(row) ? `（当前绑定 ${prBoundTargetText(row)}）` : ''),
      '解绑确认',
      { type: 'warning' },
    )
    await api('/api/powerres/unbind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        node_id: prNodeId.value,
        power_dev: row.power_dev,
        channel: row.channel,
      }),
    })
    ElMessage.success('已解绑')
    await loadPowerResOverview()
  } catch (e) {
    if (e === 'cancel' || e?.message === 'cancel') return
    if (prIsUnsupportedStatus(e && e.status)) {
      prUnsupported.value = true
      return
    }
    ElMessage.error(String(e.message || e))
  }
}

async function openPrAdd() {
  if (prUnsupported.value) return
  prAddDlg.node_id = prNodeId.value || ''
  prAddDlg.power_dev = ''
  prAddDlg.name = ''
  prAddDlg.com = ''
  prAddDlg.channel = ''
  prAddDlg.endpoint = ''
  prAddDlg.location = ''
  prAddDlg.driver = ''
  prAddDlg.busy = false
  prAddDlg.visible = true
  // 手工登记需可选任意 wirelog 节点（overview 尚无该节点时的建档兜底）
  if (!(wlNodes.value || []).length) {
    try { await loadWlNodes() } catch (e) { /* loadWlNodes 已提示 */ }
  }
}

async function submitPrAdd() {
  const nid = String(prAddDlg.node_id || '').trim()
  const powerDev = String(prAddDlg.power_dev || '').trim()
  const chRaw = prAddDlg.channel
  const endpoint = String(prAddDlg.endpoint || '').trim()
  if (!nid) {
    ElMessage.warning('请选择节点')
    return
  }
  if (!powerDev) {
    ElMessage.warning('请填写电源设备 id')
    return
  }
  const ch = Number(chRaw)
  if (!Number.isInteger(ch) || ch < 0) {
    ElMessage.warning('通道号须为非负整数')
    return
  }
  if (!endpoint) {
    ElMessage.warning('请填写端点（如 tcp://host:port）')
    return
  }
  const body = {
    node_id: nid,
    power_dev: powerDev,
    channel: ch,
    endpoint,
  }
  const name = String(prAddDlg.name || '').trim()
  const com = String(prAddDlg.com || '').trim()
  const location = String(prAddDlg.location || '').trim()
  const driver = String(prAddDlg.driver || '').trim()
  if (name) body.name = name
  if (com) body.com = com
  if (location) body.location = location
  if (driver) body.driver = driver
  prAddDlg.busy = true
  try {
    const raw = await api('/api/powerres/inventory', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    ElMessage.success('资源已登记')
    prAddDlg.visible = false
    prNodeId.value = nid
    // 刷新 overview（新建节点会进入下拉）再刷 inventory
    await loadPowerResOverview()
    prItems.value = prNormalizeInventory(raw)
  } catch (e) {
    if (prIsUnsupportedStatus(e && e.status)) {
      prUnsupported.value = true
      prAddDlg.visible = false
      return
    }
    ElMessage.error(String(e.message || e))
  } finally {
    prAddDlg.busy = false
  }
}

// ---------------- COMRes 串口终端（独立全屏 xterm 页 shell.html，浏览器 TCP shell） ----------------
function hubShellFallbackUrl(row, nodeId) {
  const node = comresNodeById(nodeId) || (wlDetail.value && wlDetail.value.node_id === nodeId ? wlDetail.value : null)
  return buildHubShellFallbackUrl(row, node)
}

async function openWlShell(row) {
  if (!portCanOpen(row)) {
    ElMessage.warning('无串口资源，无法打开')
    return
  }
  const nodeId = (row && row.node_id)
    || wlDetailId.value
    || (wlDetail.value && wlDetail.value.node_id)
  if (!nodeId) { ElMessage.warning('请先打开节点详情或选择带 node_id 的资源'); return }
  const slot = String(Number((row && row.slot) || 1))
  const { url } = buildWlShellUrl({
    nodeId,
    slot,
    name: (row && (row.com || row.com_name))
      || (wlDetail.value && wlDetail.value.display_name)
      || nodeId,
    tty: (row && (row.tty || row.com || row.com_name)) || '',
    baud: String((row && row.baud) || ''),
    pathname: window.location.pathname,
    origin: window.location.origin,
  })
  await openWlShellPage({
    url,
    pathname: window.location.pathname,
    hubUrl: hubShellFallbackUrl(row, nodeId),
    confirmUnreachable: elementWlShellConfirm(ElMessageBox),
  })
}

async function saveWlConfig() {
  const config = { ...wlConfigForm.value }
  try {
    await api('/api/wirelog/nodes/' + wlDetailId.value + '/config', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(config),
    })
    ElMessage.success('配置已下发（下次心跳生效）')
    openWlDetail(wlDetailId.value)
  } catch (e) { ElMessage.error(String(e.message || e)) }
}

function wlStatusType(s) {
  return { online: 'success', enrolled: 'info', stale: 'warning',
           offline: 'danger', dormant: 'info', retired: 'info' }[s] || 'info'
}

async function wlRetire(node) {
  try {
    await ElMessageBox.confirm(
      `确定退役节点「${node.display_name}」(${node.node_id} · ${node.ip || "未知 IP"})？退役后该节点心跳将被拒绝（可恢复需重新发放）。`,
      '退役确认', { type: 'warning' })
    await api('/api/wirelog/nodes/' + node.node_id + '/retire', { method: 'POST' })
    ElMessage.success('已退役')
    if (wlDetailId.value === node.node_id) closeWlDetail()
    loadWlNodes()
  } catch (e) {
    if (e === 'cancel' || e?.message === 'cancel') return
    ElMessage.error(String(e.message || e))
  }
}

async function wlPurge(node) {
  if (!me.value || me.value.role !== 'admin') {
    ElMessage.error('仅管理员可用')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确定退役并删除节点「${node.display_name}」(${node.node_id} · ${node.ip || "未知 IP"})？将级联清理绑定/审计/申请引用，不可恢复。`,
      '退役并删除确认', { type: 'warning', confirmButtonText: '退役并删除' })
    await api('/api/wirelog/nodes/' + node.node_id + '/purge', { method: 'POST' })
    ElMessage.success('已退役并删除')
    if (wlDetailId.value === node.node_id) closeWlDetail()
    loadWlNodes()
  } catch (e) {
    if (e === 'cancel' || e?.message === 'cancel') return
    ElMessage.error(String(e.message || e))
  }
}

async function wlDelete(node) {
  if (!me.value || me.value.role !== 'admin') {
    ElMessage.error('仅管理员可用')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确定硬删除节点「${node.display_name}」(${node.node_id} · ${node.ip || "未知 IP"})？仅可删除已退役节点。将清理该节点的串口、电源绑定、同步状态、节点审计和授权引用，不可恢复。`,
      '删除确认', { type: 'error', confirmButtonText: '删除' })
    await api('/api/wirelog/nodes/' + node.node_id, { method: 'DELETE' })
    ElMessage.success('已删除')
    if (wlDetailId.value === node.node_id) closeWlDetail()
    loadWlNodes()
  } catch (e) {
    if (e === 'cancel' || e?.message === 'cancel') return
    ElMessage.error(String(e.message || e))
  }
}

// P9：跨视图跳转
function jumpToDevice(deviceId) {
  selectedDeviceType.value = ALL_DEVICES
  detailStatusTab.value = 'all'
  statsFilter.value = 'all'
  deviceSearch.value = deviceId
  navigateAppRoute({
    page: 'devices',
    deviceType: ALL_DEVICES,
    status: 'all',
  }, { skipLoad: true })
  loadDevices()
}

function isBoundDeviceRetired(row) {
  return !!(row && row.bound_device && row.bound_device.status === 'retired')
}

function jumpToWlNode(nodeId) {
  ctrlresCard.value = 'comres'
  comresTab.value = 'nodes'
  navigateAppRoute({ page: 'ctrlres', ctrlresCard: 'comres', extraQuery: currentCtrlresExtra() })
  loadWlNodes()
  openWlDetail(nodeId)
}

// P9：设备详情侧串口卡片（弹窗）
const wlBindDlg = reactive({ visible: false, loading: false, device: null, rows: [] })

async function openDeviceWlBindings(row) {
  wlBindDlg.visible = true
  wlBindDlg.loading = true
  wlBindDlg.device = row
  wlBindDlg.rows = []
  try {
    wlBindDlg.rows = await api('/api/wirelog/device/' + row.device_id + '/bindings')
  } catch (e) { ElMessage.error(String(e.message || e)) }
  finally { wlBindDlg.loading = false }
}

const wlAssocDlg = reactive({
  visible: false, loading: false, saving: false, device: null, rows: [],
  filters: associationFilters(),
})
const wlAssocNodes = computed(() => associationNodes(wlAssocDlg.rows))
const wlAssocRows = computed(() => {
  const { keyword, nodeId, slot } = wlAssocDlg.filters
  const rows = filterAssociationOptions(wlAssocDlg.rows, keyword, nodeId, slot)
  return sortAssociationOptions(rows, wlAssocDlg.device?.device_id)
})

function changeAssociationFilters(changes) {
  wlAssocDlg.filters = updateAssociationFilters(wlAssocDlg.filters, changes)
}

function clearAssociationFilters() {
  wlAssocDlg.filters = associationFilters()
}

function canManageWirelogAssociation() {
  return !!(me.value && me.value.role === 'admin')
}

const forceSource = ref(null)
const replacementRevision = ref('')
const replacement = computed(() => replacementState(wlAssocDlg.rows, wlAssocDlg.device?.device_id))
const replacementOptions = computed(() => replacement.value.options)

async function selectPortTarget(row) {
  if (!canManageWirelogAssociation()) return
  forceSource.value = row
  replacementRevision.value = ''
  wlAssocDlg.device = null
  wlAssocDlg.rows = []
  wlAssocDlg.filters = associationFilters(row)
  wlAssocDlg.visible = true
  await loadDevices()
}

async function forceAssociation(row) {
  const device = wlAssocDlg.device
  if (!canManageWirelogAssociation() || !device || !row.can_force_rebind) return
  const other = replacementOptions.value.find(r => r.revision === replacementRevision.value)
  if (row.replace_required && !other) return ElMessage.warning('目标已满三路，请先选择替换端口')
  let body
  try {
    const {value} = await ElMessageBox.prompt('请填写现场核实依据。操作将记录在审计日志中。', '强制换绑原因',
      {inputPattern: /\S/, inputErrorMessage: '原因必填'})
    body = forceBindBody(row, device.device_id, value, other)
    if (!body) return
    const removed = row.replace_required ? '\n同时解除 ' + other.node_id + ' 路' + other.slot : ''
    await ElMessageBox.confirm(associationConfirmText('rebind', row, device) + removed +
      '\n强制操作会覆盖原归属，离线端口仍不可用。原因 ' + body.reason, '再次确认强制换绑',
      {type: 'warning', confirmButtonText: '确认强制换绑'})
  } catch { return }
  wlAssocDlg.saving = true
  try {
    await api('/api/wirelog/nodes/' + encodeURIComponent(row.node_id) + '/force-bind',
      {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})
    ElMessage.success('已强制换绑')
  } catch (e) {
    ElMessage.error(e.apiMessage || e.message)
  } finally {
    wlAssocDlg.saving = false
    await Promise.allSettled([loadWirelogAssociation(), loadDevices(), loadComresResources(0), refreshVirtualBindings(true)])
    const affected = [row.owner_device_id, device.device_id]
    if (devicePage.value && affected.includes(devicePage.value.device_id)) refreshDevicePage()
    if (wlBindDlg.visible && affected.includes(wlBindDlg.device?.device_id)) openDeviceWlBindings(wlBindDlg.device)
  }
}

let associationRequest = 0
async function loadWirelogAssociation() {
  const request = ++associationRequest
  replacementRevision.value = ''
  const device = wlAssocDlg.device
  if (!device || !device.device_id) return
  wlAssocDlg.rows = []
  wlAssocDlg.loading = true
  try {
    const r = await api('/api/wirelog/association-options?device_id=' + encodeURIComponent(device.device_id))
    if (request !== associationRequest || device.device_id !== wlAssocDlg.device?.device_id) return
    wlAssocDlg.rows = Array.isArray(r && r.items) ? r.items : []
  } catch (e) {
    if (request !== associationRequest) return
    ElMessage.error(String(e.message || e))
  } finally { if (request === associationRequest) wlAssocDlg.loading = false }
}

async function openWirelogAssociation(row) {
  if (!canManageWirelogAssociation()) {
    ElMessage.error('仅管理员可用')
    return
  }
  if (!row || !row.device_id) return
  wlAssocDlg.visible = true
  forceSource.value = null
  wlAssocDlg.device = row
  clearAssociationFilters()
  wlAssocDlg.rows = []
  await loadWirelogAssociation()
}

function wlAssocAction(row) {
  return associationAction(row, wlAssocDlg.device && wlAssocDlg.device.device_id)
}

function wlAssocBlocked(row) {
  return associationBlockedReason(row, wlAssocDlg.device)
}

async function submitWirelogAssociation(row) {
  const device = wlAssocDlg.device
  if (!canManageWirelogAssociation() || !device || !row) return
  const blocked = associationBlockedReason(row, device)
  if (blocked) {
    ElMessage.warning(blocked)
    return
  }
  const action = associationAction(row, device.device_id)
  try {
    await ElMessageBox.confirm(
      associationConfirmText(action, row, device),
      associationConfirmTitle(action),
      { type: 'warning', confirmButtonText: '确认' + associationActionLabel(action), cancelButtonText: '取消' },
    )
  } catch { return }
  wlAssocDlg.saving = true
  try {
    await api('/api/wirelog/nodes/' + row.node_id + '/bind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(associationBindBody(row, device.device_id, action === 'unbind')),
    })
    ElMessage.success('已' + associationActionLabel(action))
    await loadWirelogAssociation()
    loadDevices()
    if (devicePage.value && devicePage.value.device_id === device.device_id) {
      refreshDevicePage()
    }
    if (wlBindDlg.visible && wlBindDlg.device && wlBindDlg.device.device_id === device.device_id) {
      openDeviceWlBindings(wlBindDlg.device)
    }
  } catch (e) {
    ElMessage.error(String((e && (e.apiMessage || e.message)) || e))
    await loadWirelogAssociation()
  } finally { wlAssocDlg.saving = false }
}

function switchPage(key) {
  phoneMenu.value = false
  const route = routeFromPageKey(key, {
    ctrlresCard: (key === 'wirelog' || key === 'powerres') ? undefined : ctrlresCard.value,
    schedulingTab: schedulingTab.value,
    extraQuery: (key === 'ctrlres' || key === 'wirelog' || key === 'powerres') ? currentCtrlresExtra() : {},
  })
  if (route.page === 'devices') goDevices()
  navigateAppRoute(route)
}

// 从看板等入口跳到资源调度并指定子标签
function goScheduling(tab) {
  schedulingTab.value = tab
  navigateAppRoute({ page: 'scheduling', schedulingTab: tab || 'leases' })
}

// ---- 启动 / 登录 ----
async function boot() {
  booting.value = true
  try {
    const st = await api('/api/auth/setup-status')
    needsSetup.value = !!st.needs_setup
  } catch (e) { needsSetup.value = false }
  if (!needsSetup.value) {
    try {
      const r = await fetch(apiUrl('/api/auth/me'), { credentials: 'include' })
      me.value = r.ok ? await r.json() : null
    } catch (e) { me.value = null }
  }
  booting.value = false
  if (me.value) {
    enterWorkspaceAfterAuth()
  } else {
    // 未登录：只解析路由状态（登录页不显主界面），不加载任何受保护数据
    resolveLegacyRoute(true)
  }
}

/** 已有会话进入工作区（boot 恢复会话 / doLogin 登录成功 共用）：解析路由并加载对应页面数据 */
function enterWorkspaceAfterAuth() {
  loadVersionInfo({ allowRetry: true })
  loadHealthInfo()
  loadProductTypes()
  loadBuildServers()
  const routed = resolveLegacyRoute()
  if (!routed) {
    navigateAppRoute({ page: 'devices', deviceType: null, status: 'all' }, { replace: true })
  }
}
onMounted(() => {
  boot()
  startLeaseTick()
  window.addEventListener('popstate', () => onBrowserRouteChange(true))
  window.addEventListener('hashchange', () => onBrowserRouteChange(false))
  // 回到窗口/切回设备中心时刷新一次串口统计，避免页面长时间挂着显示旧值
  document.addEventListener('visibilitychange', () => {
    // 回前台：COMRes 走静默入口（与 timer 共用 busy/1s 合并，避免双打）；设备中心保留原一次性刷新
    if (!document.hidden && me.value) {
      if (comresPageActive()) kickComresRefresh()
      else if (active.value === 'devices') loadComresResources(0)
    }
    // 0.54.43：PowerRes 页面隐藏暂停轮询（prPollTick 自身判可见性）；回来立刻刷一次
    if (!document.hidden && prPageActive()) prSilentRefresh()
  })
})
onUnmounted(() => {
  stopLeaseTick()
  stopComresPoll()
})
// 进入/离开 COMRes 卡片：启停静默轮询；进入时立即静默一次
watch(() => comresPageActive(), (v) => {
  if (v) {
    startComresPoll()
    kickComresRefresh()
  } else {
    stopComresPoll()
  }
})
watch(active, (v) => {
  if (v === 'devices' && me.value) loadComresResources(0)
})

async function offerBrowserSave(email, password) {
  // SPA 异步登录不会自动触发浏览器保存提示，显式调用 Credential Management API
  // （Chromium 系支持；非安全上下文或不支持时静默跳过）。
  try {
    if (window.PasswordCredential && window.navigator && navigator.credentials) {
      const cred = new window.PasswordCredential({ id: email, password, name: email })
      await navigator.credentials.store(cred)
    }
  } catch (e) { /* 用户拒绝或不支持，忽略 */ }
}

async function finishAssist() {
  try {
    me.value = await api('/api/auth/me')
    qrLogin.value = false
    loginToken.value = ''
    enterWorkspaceAfterAuth()
  } catch (e) {
    loginError.value = e.message
    qrLogin.value = false
  }
}

let assistMonitor
watch(me, user => {
  clearInterval(assistMonitor)
  if (user?.temporary) {
    assistMonitor = setInterval(async () => {
      try {
        const response = await fetch(apiUrl('/api/auth/me'), { cache:'no-store' })
        if (response.status === 401 && me.value === user) location.reload()
      } catch { /* 网络恢复后重新校验 */ }
    }, 10000)
  }
})
onUnmounted(() => clearInterval(assistMonitor))

async function doLogin() {
  loginError.value = ''
  const token = loginToken.value.trim()
  try {
    me.value = await api('/api/auth/login', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token, remember: phone && rememberPhone.value }),
    })
    if (!assistLink.value) await offerBrowserSave(me.value.email, token)
    loginToken.value = ''
    // 登录后按当前路由/原停留页面进入工作区（深链书签、会话过期后重登都能回到原页面）
    enterWorkspaceAfterAuth()
  } catch (e) { loginError.value = e.message }
}

// me 从空变为有值时（含刷新后 cookie 恢复以外的路径）再拉一次版本
watch(me, (cur, prev) => {
  if (cur && !prev) loadVersionInfo({ allowRetry: true })
})

async function doLogout() {
  try { await api('/api/auth/logout', { method: 'POST' }) } catch (e) { /* ignore */ }
  me.value = null
  phoneMenu.value = false
  rememberPhone.value = false
  qrLogin.value = false
  active.value = 'devices'
  setupResult.value = null
  closePreview()
  closeWlDetail()
  credentials.value = []
}

async function doSetup() {
  setupError.value = ''
  try {
    setupResult.value = await api('/api/auth/setup', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: setupEmail.value.trim(), name: setupName.value.trim() }),
    })
    needsSetup.value = false
  } catch (e) { setupError.value = e.message }
}

async function gotoLoginFromSetup() {
  loginToken.value = setupResult.value.token
  setupResult.value = null
  await doLogin()
}

// ---- 通讯录 ----
async function addContact() {
  if (!contactForm.value.email.trim()) { ElMessage.warning('请填邮箱'); return }
  try {
    await api('/api/contacts', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(contactForm.value),
    })
    ElMessage.success('已新增联系人')
    contactForm.value = { email: '', name: '', note: '' }
    loadContacts()
  } catch (e) { ElMessage.error(e.message) }
}
function openEdit(row) { editRow.value = { email: row.email, name: row.name, note: row.note }; editDialog.value = true }
async function saveEdit() {
  try {
    await api('/api/contacts/' + encodeURIComponent(editRow.value.email), {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: editRow.value.name, note: editRow.value.note }),
    })
    ElMessage.success('已保存')
    editDialog.value = false
    loadContacts()
  } catch (e) { ElMessage.error(e.message) }
}
async function deleteContact(row) {
  try {
    await api('/api/contacts/' + encodeURIComponent(row.email), { method: 'DELETE' })
    ElMessage.success('已删除')
    loadContacts()
  } catch (e) { ElMessage.error(e.message) }
}

// ---- SMTP ----
async function saveSmtp() {
  try {
    smtp.value = await api('/api/settings/smtp', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(smtp.value),
    })
    ElMessage.success('SMTP 配置已保存')
  } catch (e) { ElMessage.error(e.message) }
}
async function testSmtp() {
  if (!smtpTestTo.value.trim()) { ElMessage.warning('请填收件人邮箱'); return }
  try {
    await saveSmtp()
    const r = await api('/api/settings/smtp/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ to: smtpTestTo.value.trim() }),
    })
    ElMessage.success('测试邮件已发送至 ' + r.to)
  } catch (e) { ElMessage.error('发送失败：' + e.message) }
}

// ---- 发接入凭据（两步式：生成预览 -> 确认发送） ----
function addManualHolder() {
  const name = (holderDraft.value.name || '').trim()
  if (!name) { ElMessage.warning('请填写姓名'); return }
  const note = (holderDraft.value.note || '').trim()
  sendForm.value.manual_holders.push(note ? { name, note } : { name })
  holderDraft.value = { name: '', note: '' }
}
function removeManualHolder(idx) {
  sendForm.value.manual_holders.splice(idx, 1)
}
async function generateCredentials() {
  if (generating.value) return
  generating.value = true
  sendResults.value = []
  try {
    preview.value = await api('/api/credentials/batch-generate', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...sendForm.value, idempotency_key: idempotencyKey.value }),
    })
    previewVisible.value = true
  } catch (e) { ElMessage.error(e.message) } finally { generating.value = false }
}

async function confirmSend() {
  if (!preview.value || sending.value) return
  sending.value = true
  try {
    const r = await api('/api/credentials/batch-send', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ batch_id: preview.value.batch_id }),
    })
    sendResults.value = r.results || []
    const ok = sendResults.value.filter(x => x.sent).length
    const failed = sendResults.value.length - ok
    if (failed) ElMessage.warning('已发邮件给 ' + ok + ' 人，' + failed + ' 人发送失败')
    else ElMessage.success('已发邮件给 ' + ok + ' 人')
    previewVisible.value = false
    preview.value = null
    newIdempotencyKey()
    loadCredentials()
  } catch (e) { ElMessage.error(e.message) } finally { sending.value = false }
}

function closePreview() {
  previewVisible.value = false
  preview.value = null
  newIdempotencyKey()
}

async function copyText(text, okMsg) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
    } else {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    ElMessage.success(okMsg || '已拷贝')
  } catch (e) { ElMessage.error('拷贝失败：' + e.message) }
}

function copyToken(token) { copyText(token, '已拷贝 token') }
function copyMcpConfig() {
  if (!preview.value) return
  copyText(preview.value.mcp_config_text, '已拷贝 MCP 配置 JSON')
}

// ---- 凭据 / 机型 ----
async function revokeCredential(id) {
  try {
    const { value: reason } = await ElMessageBox.prompt('请填写吊销原因（将强制回收其名下设备）', '吊销凭据', {
      confirmButtonText: '吊销并回收', cancelButtonText: '取消',
      inputValue: '管理员吊销', inputValidator: (v) => !!(v && v.trim()) || '原因不能为空',
    })
    await api('/api/credentials/' + id + '/revoke', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: reason.trim() }),
    })
    ElMessage.success('已吊销并强制回收其活跃租约'); loadCredentials(); loadLeases()
  } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败') }
}
async function restoreCredential(id) {
  try {
    await ElMessageBox.confirm('确认恢复该凭据？恢复后即可重新用于 MCP/Web 登录。', '恢复凭据', {
      confirmButtonText: '恢复', cancelButtonText: '取消', type: 'warning',
    })
    await api('/api/credentials/' + id + '/restore', { method: 'POST' })
    ElMessage.success('已恢复'); loadCredentials()
  } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败') }
}
async function deleteCredential(id) {
  try {
    await ElMessageBox.confirm('确认硬删除该凭据？此操作不可恢复；若仍有租约引用将被拒绝。', '删除凭据', {
      confirmButtonText: '删除', cancelButtonText: '取消', type: 'error',
    })
    await api('/api/credentials/' + id, { method: 'DELETE' })
    ElMessage.success('已删除'); loadCredentials()
  } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败') }
}
async function forceDeleteCredential(id) {
  try {
    const { value: confirmText } = await ElMessageBox.prompt(
      '强制删除将永久清除该凭据及其全部关联租约、排队记录，且不可恢复。如确认请输入“删除”。',
      '管理员强制删除', {
        confirmButtonText: '强制删除', cancelButtonText: '取消', type: 'error',
        inputValidator: (v) => v === '删除' || '请输入“删除”二字确认',
      })
    await api('/api/credentials/' + id + '?force=true', { method: 'DELETE' })
    ElMessage.success('已强制删除并清理关联数据'); loadCredentials()
  } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败') }
}
function resolveForceReleaseRow(rowOrId) {
  if (rowOrId && typeof rowOrId === 'object') return rowOrId
  const leaseId = String(rowOrId || '')
  return (leases.value || []).find((r) => r.lease_id === leaseId)
    || (releasingDevices.value || []).find((r) => r.lease_id === leaseId)
    || { lease_id: leaseId }
}
async function forceReleaseLease(rowOrId, retry = false) {
  const row = resolveForceReleaseRow(rowOrId)
  const leaseId = row.lease_id
  if (!leaseId) {
    ElMessage.error('缺少租约编号，请刷新后再操作')
    return
  }
  if (me.value?.role !== 'admin') {
    ElMessage.warning(row.state === 'RESERVED' ? '仅管理员可释放预留' : '仅管理员可强制回收')
    return
  }
  try {
    const title = debugLeaseActionLabel(row, retry)
    const { value: reason } = await ElMessageBox.prompt(
      debugLeaseConfirmText(row, { retry }),
      title, {
        confirmButtonText: title, cancelButtonText: '取消',
        inputValue: '管理员' + title, inputValidator: (v) => !!(v && v.trim()) || '原因不能为空',
        customStyle: { whiteSpace: 'pre-line' },
      })
    const result = await api('/api/leases/' + encodeURIComponent(leaseId) + '/force-release?reason=' + encodeURIComponent(reason.trim()), { method: 'POST' })
    if (result?.state === 'RELEASING') ElMessage.warning('已提交' + title + '，等待端侧确认（' + (result.state || 'RELEASING') + '），可在「异常/待修复」查看')
    else if (result?.idempotent) ElMessage.success('租约已结束（' + (result.state || '') + '）')
    else ElMessage.success((row.state === 'RESERVED' ? '预留已释放' : '租约已结束') + (result?.state ? '（' + result.state + '）' : ''))
    loadLeases()
    loadDevices()
  } catch (e) { if (!['cancel', 'close'].includes(e)) ElMessage.error(e.message || '操作失败') }
}
async function renewCredential(id) {
  await api('/api/credentials/renew', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ credential_id: id, days: 90 }),
  })
  ElMessage.success('已续期 90 天'); loadCredentials()
}
function isSelfCredentialRow(row) {
  if (!me.value || !row) return false
  if (me.value.credential_id != null) return row.id === me.value.credential_id
  // auth/me 未暴露 credential_id 时：同邮箱且同 role 保守视为当前会话凭据
  return row.email === me.value.email && row.role === me.value.role
}
async function editAccountName(row) {
  try {
    const { value } = await ElMessageBox.prompt(
      row.email + ' 的所有凭据将共用此姓名。邮箱、Token 和现有租约保持不变。',
      '编辑姓名', {
        inputValue: row.name === row.email ? '' : (row.name || ''),
        inputPlaceholder: '请输入姓名',
        inputValidator: v => (!!v?.trim() && [...v.trim()].length <= 128) || '请输入 1 至 128 个字符',
        confirmButtonText: '保存', cancelButtonText: '取消',
      })
    const saved = await api('/api/credentials/' + row.id + '/name', {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: value.trim() }),
    })
    for (const item of [...credentials.value, ...contacts.value, ...leases.value]) {
      if (item.email === saved.email) item.name = saved.name
    }
    if (me.value?.email === saved.email) me.value.name = saved.name
    ElMessage.success('已更新账号姓名')
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '修改姓名失败')
  }
}

async function setCredentialRole(row, role) {
  const promote = role === 'admin'
  try {
    await ElMessageBox.confirm(
      promote
        ? '将该凭据提升为管理员？其持有者将立即获得管理员权限（强制回收/发凭据/机型管理等）。'
        : '将该凭据降为普通用户？其权限立即收窄为普通用户。',
      promote ? '设为管理员' : '设为普通用户',
      { confirmButtonText: '确认', cancelButtonText: '取消', type: promote ? 'warning' : 'warning' },
    )
    await api('/api/credentials/' + row.id + '/role', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role }),
    })
    ElMessage.success(promote ? '已设为管理员' : '已设为普通用户')
    loadCredentials()
  } catch (e) {
    if (e === 'cancel') return
    ElMessage.error(e.message || '操作失败')
  }
}
async function disableProductType(code) {
  try {
    await api('/api/product-types/' + encodeURIComponent(code) + '/disable', { method: 'POST' })
    ElMessage.success('已停用 ' + code)
    loadProductTypes(); loadSettings()
  } catch (e) { ElMessage.error(e.message) }
}
async function deleteProductType(code) {
  try {
    await ElMessageBox.confirm(
      `确定删除机型「${code}」？此操作不可恢复。若仍有设备/活动租约/排队引用将拒绝删除。`,
      '删除设备类型',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch (e) { return }
  try {
    await api('/api/product-types/' + encodeURIComponent(code), { method: 'DELETE' })
    ElMessage.success('已删除 ' + code)
    loadProductTypes(); loadSettings()
  } catch (e) {
    const msg = e.message || String(e)
    // 409 时把后端 detail 原样提示（api() 已拼进 Error.message）
    ElMessageBox.alert(msg.replace(/^.* -> /, ''), '无法删除', { type: 'error' })
  }
}
async function enableProductType(code) {
  try {
    await api('/api/product-types/' + encodeURIComponent(code), {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: true }),
    })
    ElMessage.success('已启用 ' + code)
    loadProductTypes(); loadSettings()
  } catch (e) { ElMessage.error(e.message) }
}
const enabledProductTypes = computed(() => productTypes.value.filter(p => p.enabled))
const disabledProductTypes = computed(() => productTypes.value.filter(p => !p.enabled))
// v0.54.8（#8436）：新增设备留空名称时将采用的默认名（机型展示名优先）
const deviceAddDefaultName = computed(() => {
  const mc = deviceAddConfirm.value.model_class
  if (!mc) return ''
  const t = productTypes.value.find((p) => p.type_code === mc)
  const name = (t && t.display_name || '').trim()
  return name && name !== mc ? name : ''
})
function openPtEdit(row) {
  ptEditRow.value = {
    type_code: row.type_code, display_name: row.display_name || '',
    has_screen: !!row.has_screen, has_led: !!row.has_led,
    serial_count: row.serial_count === undefined || row.serial_count === null ? 1 : row.serial_count,
    adb_port: row.adb_port || 5555, model_pattern: row.model_pattern || '',
    defconfig: row.defconfig || '', sdk_repo_cmd: row.sdk_repo_cmd || '',
    build_cmd: row.build_cmd || '', image_path: row.image_path || '',
    notes: row.notes || '',
    chip_model: row.chip_model || '', float_abi: row.float_abi || 'auto', has_fpu: !!row.has_fpu,
    build_server_id: row.build_server_id || null,
    new_type_code: row.type_code,
    flash_method: row.flash_method || 'db',
    feature_filter: parseFeatureFilter(row.feature_filter),
    db_project_name: row.db_project_name || '',
    db_features: [], db_probing: false,
  }
  ptEditDialog.value = true
}
async function savePtEdit() {
  const newCode = (ptEditRow.value.new_type_code || '').trim()
  if (!newCode) { ElMessage.warning('type_code 不能为空'); return }
  try {
    const r = await api('/api/product-types/' + encodeURIComponent(ptEditRow.value.type_code), {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        new_type_code: newCode,
        display_name: ptEditRow.value.display_name,
        has_screen: ptEditRow.value.has_screen, has_led: ptEditRow.value.has_led,
        serial_count: ptEditRow.value.serial_count, adb_port: ptEditRow.value.adb_port,
        model_pattern: ptEditRow.value.model_pattern,
        defconfig: ptEditRow.value.defconfig, sdk_repo_cmd: ptEditRow.value.sdk_repo_cmd,
        build_cmd: ptEditRow.value.build_cmd, image_path: ptEditRow.value.image_path,
        notes: ptEditRow.value.notes,
        chip_model: ptEditRow.value.chip_model, float_abi: ptEditRow.value.float_abi,
        has_fpu: ptEditRow.value.has_fpu, build_server_id: ptEditRow.value.build_server_id,
        ...ptFlashPayload(ptEditRow.value),
      }),
    })
    const movedDev = (r && r.moved_devices) || 0
    const movedJob = (r && r.moved_flash_jobs) || 0
    const movedQueue = (r && r.moved_queue_entries) || 0
    const movedParts = []
    if (movedDev) { movedParts.push(movedDev + ' 台设备') }
    if (movedQueue) { movedParts.push(movedQueue + ' 条排队') }
    if (movedJob) { movedParts.push(movedJob + ' 条刷机记录') }
    ElMessage.success(
      movedParts.length
        ? ('已保存（' + r.complete_label + '），type_code 已改为 ' + r.type_code + '，同步调整 ' + movedParts.join('、'))
        : ('已保存（' + r.complete_label + '）')
    )
    if (r && r.name_warning) { ElMessage.warning(r.name_warning) }
    ptEditDialog.value = false
    loadProductTypes(); loadSettings()
    if (movedDev) { loadDevices() }
  } catch (e) { ElMessage.error(e.message) }
}

function filterAudit(action) { auditAction.value = action || ''; loadAudit() }

// ---- v0.16 / 1.2.8：版本信息加载（登录后重拉、允许 1 次重试、3s 降级、点击重试）----
function clearVersionLoadTimer() {
  if (versionLoadTimer != null) {
    clearTimeout(versionLoadTimer)
    versionLoadTimer = null
  }
}
function armVersionLoadTimeout() {
  clearVersionLoadTimer()
  versionLoadTimer = setTimeout(() => {
    versionLoadTimer = null
    if (versionLoadState.value === 'loading') {
      versionLoadState.value = 'error'
      if (!versionInfo.value) versionInfo.value = null
    }
  }, VERSION_LOADING_TIMEOUT_MS)
}
async function fetchVersionOnce() {
  const info = await api('/api/version')
  const v = info && String(info.version || '').trim()
  if (!v) throw new Error('empty version')
  return info
}
async function loadVersionInfo(opts = {}) {
  const allowRetry = opts.allowRetry !== false
  versionLoadState.value = 'loading'
  armVersionLoadTimeout()
  try {
    let info
    try {
      info = await fetchVersionOnce()
    } catch (e1) {
      if (!allowRetry) throw e1
      info = await fetchVersionOnce()
    }
    versionInfo.value = info
    versionLoadState.value = 'ok'
  } catch (e) {
    versionInfo.value = null
    versionLoadState.value = 'error'
  } finally {
    clearVersionLoadTimer()
  }
}
function retryVersionInfo() {
  loadVersionInfo({ allowRetry: true })
}
async function loadHealthInfo() {
  try { healthInfo.value = await api('/api/health') } catch (e) { healthInfo.value = null }
}

// ---- v0.15：新增机型（先 POST 建基础记录，再 PUT 补工程字段）----
function resetPtCreate() {
  ptCreateRow.value = {
    type_code: '', display_name: '', has_screen: false, has_led: false, serial_count: 1,
    adb_port: 5555, model_pattern: '',
    defconfig: '', sdk_repo_cmd: '', build_cmd: '', image_path: '', notes: '',
    chip_model: '', float_abi: 'auto', has_fpu: false, build_server_id: null, copy_from: '',
    flash_method: 'db', feature_filter: [], db_project_name: '', db_features: [], db_probing: false,
  }
  ptAllowIncomplete.value = false
  ptCreateTitle.value = '新增机型'
  ptCreateForm.value?.clearValidate?.()
}
function openPtCreate() {
  resetPtCreate()
  ptCreateDialog.value = true
}
// v0.28.7：派生机型 —— 以某机型为模板克隆一行（工程配置/芯片浮点/编译服务器全部带过来），
// 只换 type_code 与名称；不搬运任何设备，原设备仍留在模板机型上。
// 两个入口：机型列表行「派生」、每台设备操作列「派生」（该设备当前机型为模板）。
async function openPtDerive(row, fromDevice) {
  const code = fromDevice ? (row.model_class || '') : (row.type_code || '')
  if (!code) { ElMessage.warning('该设备还没有机型，无法派生机型'); return }
  // v0.29.3：直接向服务端要模板的完整配置（含镜像/编译/芯片/编译服务器），
  // 不再依赖页面内存里的列表快照，保证派生弹窗一打开就带全，只需改差异项。
  let tpl = null
  try {
    tpl = await api('/api/product-types/' + encodeURIComponent(code))
  } catch (e) {
    tpl = productTypes.value.find((p) => p.type_code === code) || null
  }
  if (!tpl) { ElMessage.warning('机型 ' + code + ' 不在当前列表，请刷新后重试'); return }
  resetPtCreate()
  ptCreateRow.value = {
    type_code: code + '_copy',
    display_name: (tpl.display_name || code) + '-副本',
    has_screen: !!tpl.has_screen, has_led: !!tpl.has_led,
    serial_count: tpl.serial_count === undefined || tpl.serial_count === null ? 1 : tpl.serial_count,
    adb_port: tpl.adb_port || 5555, model_pattern: tpl.model_pattern || '',
    defconfig: tpl.defconfig || '', sdk_repo_cmd: tpl.sdk_repo_cmd || '',
    build_cmd: tpl.build_cmd || '', image_path: tpl.image_path || '',
    notes: tpl.notes || '',
    chip_model: tpl.chip_model || '', float_abi: tpl.float_abi || 'auto',
    has_fpu: !!tpl.has_fpu, build_server_id: tpl.build_server_id || null,
    copy_from: code,
    flash_method: tpl.flash_method || 'db',
    feature_filter: parseFeatureFilter(tpl.feature_filter),
    db_project_name: tpl.db_project_name || '',
    db_features: [], db_probing: false,
  }
  ptCreateTitle.value = '派生机型（模板 ' + code + '）'
  ptCreateDialog.value = true
}
async function submitPtCreate() {
  if (!ptCreateForm.value) return
  try {
    await ptCreateForm.value.validate()
  } catch (e) {
    ElMessage.warning('请先补齐必填字段，或勾选「允许不完整（仅测试）」')
    return
  }
  const row = ptCreateRow.value
  const code = row.type_code.trim()
  ptCreateSaving.value = true
  try {
    await api('/api/product-types', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        type_code: code, display_name: row.display_name,
        has_screen: row.has_screen, has_led: row.has_led, serial_count: row.serial_count,
        adb_port: row.adb_port, model_pattern: row.model_pattern,
        copy_from: row.copy_from || null,
        defconfig: row.defconfig, sdk_repo_cmd: row.sdk_repo_cmd, build_cmd: row.build_cmd,
        image_path: row.image_path, notes: row.notes,
        chip_model: row.chip_model, float_abi: row.float_abi, has_fpu: row.has_fpu,
        build_server_id: row.build_server_id,
        ...ptFlashPayload(row),
      }),
    }).then((r) => { if (r && r.name_warning) { ElMessage.warning(r.name_warning) } })
    // 派生：后端已在一次请求里整行复制（含工程字段），不用再 PUT；普通新增仍走两步。
    if (!row.copy_from) {
      await api('/api/product-types/' + encodeURIComponent(code), {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          defconfig: row.defconfig, sdk_repo_cmd: row.sdk_repo_cmd, build_cmd: row.build_cmd,
          image_path: row.image_path, notes: row.notes,
          chip_model: row.chip_model, float_abi: row.float_abi, has_fpu: row.has_fpu,
          build_server_id: row.build_server_id,
          ...ptFlashPayload(row),
        }),
      })
    }
    ElMessage.success(row.copy_from
      ? ('已派生机型 ' + code + '（模板 ' + row.copy_from + '）')
      : ('已新增机型 ' + code))
    ptCreateDialog.value = false
    loadProductTypes(); loadSettings()
  } catch (e) {
    ElMessage.error(e.message)
  } finally {
    ptCreateSaving.value = false
  }
}
function offerCountdown(row) {
  if (row.state !== 'OFFERED' || row.offer_remaining_seconds == null) return '-'
  const s = row.offer_remaining_seconds
  return s > 0 ? `${s} 秒后过期` : '已过期'
}
const statusTag = {
  available: 'success', occupied: 'warning', pending: 'info',
  pending_removal: 'warning', retired: 'info', offline: 'danger', maintenance: 'danger',
  ignored: 'info', // 已忽略：灰色 info + plain 空心（与 retired 的 light 实心、offline 的 danger 区分）
}
function statusText(row) { return row.status === 'ignored' ? '已忽略' : row.status }
const reviewBusy = ref(false)
const reviewChoice = ref({})
function reviewTarget(row) {
  const ids = row.review?.duplicates || []
  if (ids.length !== 1) return null
  return devices.value.find(d => d.device_id === ids[0] && d.model_class && d.ip === row.ip)
}
async function resolveReview(row, peer) {
  if (reviewBusy.value) return
  const code = reviewChoice.value[row.device_id]
  const text = peer
    ? `实时核对 ADB 网卡和串口 MAC，匹配后保留 ${peer.device_id}（${peer.model_class}），迁移串口和电源，归档 ${row.device_id}。历史记录保留在原 ID 下。`
    : `将 ${row.display_name || row.device_id} 归入「${code}」并纳入该品类调度？`
  try {
    await ElMessageBox.confirm(text, peer ? '核实并合并设备' : '确认归类', { type: 'warning' })
  } catch { return }
  reviewBusy.value = true
  try {
    await api('/api/devices/' + encodeURIComponent(row.device_id) + (peer ? '/merge' : ''), {
      method: peer ? 'POST' : 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(peer ? { target_id: peer.device_id } : { model_class: code }),
    })
    ElMessage.success(peer ? '已合并，保留 ' + peer.device_id : '已归入 ' + code)
    delete reviewChoice.value[row.device_id]
    await Promise.all([loadDevices(), loadDashboard()])
  } catch (e) { ElMessage.error(e.message) }
  finally { reviewBusy.value = false }
}
function isComresPlaceholder(row) {
  return !!(row && row.register_channel === 'comres_tcp'
    && (!row.model_class || String(row.display_name || '').startsWith('comres-')))
}
const legendHealth = [
  { level: 'L3', meaning: '健康，默认可申请' },
  { level: 'L2', meaning: '可疑，最近巡检有波动，默认不分配' },
  { level: 'L1', meaning: '降级，多次探测失败' },
  { level: 'L0', meaning: '离线 / 完全不可达' },
]
const legendDevice = [
  { state: 'available', meaning: '空闲，可申请' },
  { state: 'occupied', meaning: '已被租用' },
  { state: 'pending', meaning: '注册中' },
  { state: 'offline', meaning: '离线' },
]
const legendLease = [
  { state: 'GRANTED', meaning: '在用' },
  { state: 'EXPIRING', meaning: '宽限期，即将到期' },
  { state: 'RESERVED', meaning: '排到 offer 窗口，待确认' },
]
const legendQueue = [
  { state: 'QUEUED', meaning: '排队中' },
  { state: 'OFFERED', meaning: '已发 offer，60 秒内确认' },
  { state: 'GRANTED', meaning: '已分配' },
  { state: 'CANCELLED', meaning: '已取消' },
]
const legendRole = [
  { role: 'admin', meaning: '全量查看 + 强制回收 + 发凭据 + 机型管理' },
  { role: 'user', meaning: '只看自己的租约与申请' },
]
</script>

<template>
  <div v-if="booting" class="auth-screen"><p>加载中…</p></div>

  <!-- 首次引导：库中无任何 admin token -->
  <div v-else-if="needsSetup" class="auth-screen">
    <el-card class="auth-card">
      <h2>Quamm TRES · 首次引导</h2>
      <template v-if="!setupResult">
        <p>系统中还没有任何管理员凭据。请填写邮箱，生成第一个管理员 token。</p>
        <el-form label-width="70px">
          <el-form-item label="邮箱"><el-input v-model="setupEmail" placeholder="admin@quaming.com" /></el-form-item>
          <el-form-item label="姓名"><el-input v-model="setupName" placeholder="可选" /></el-form-item>
          <el-form-item><el-button type="primary" @click="doSetup">生成管理员 token</el-button></el-form-item>
        </el-form>
        <p v-if="setupError" class="err">{{ setupError }}</p>
      </template>
      <template v-else>
        <p>管理员凭据已生成，请复制保存（仅显示这一次）：</p>
        <el-input type="textarea" :rows="3" readonly :model-value="setupResult.token" />
        <el-button type="primary" style="margin-top: 12px" @click="gotoLoginFromSetup">用此 token 登录</el-button>
      </template>
    </el-card>
  </div>

  <!-- 登录页 -->
  <div v-else-if="!me" class="auth-screen login-bg">
    <section class="login-panel">
      <header>
        <b><span>Q</span> Quamm TRES</b>
        <button v-if="!phone" @click="qrLogin = !qrLogin; loginError = ''">
          <svg v-if="!qrLogin" width="17" height="17" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <path d="M2 2h6v6H2zM12 2h6v6h-6zM2 12h6v6H2zM12 11v4h6v4M17 11h2M12 18h2"/>
          </svg>{{ qrLogin ? 'Token 登录' : '扫码登录' }}
        </button>
      </header>
      <h2 v-if="assistLink">登录后授权电脑</h2>
      <h2 v-else>{{ qrLogin ? '手机扫码登录' : '登录控制台' }}</h2>
      <ComputerLogin v-if="qrLogin && !phone" @login="finishAssist" />
      <form v-else autocomplete="on" @submit.prevent="doLogin">
        <p v-if="assistLink">输入邮件中的 Token，登录后直接核对电脑信息。确认前电脑不会登录。</p>
        <p v-else>{{ phone ? '输入邮件中的 Token，登录后可为电脑扫码授权。' : '使用与 MCP 相同的接入凭据，或用手机扫码。' }}</p>
        <label for="login-token">接入凭据</label>
        <el-input id="login-token" v-model="loginToken" type="password" show-password name="token"
          size="large" autocomplete="current-password" placeholder="rr_..." />
        <el-checkbox v-if="phone" v-model="rememberPhone">在此手机上保持登录 30 天</el-checkbox>
        <el-button type="primary" size="large" native-type="submit" :disabled="!loginToken.trim()">{{ assistLink ? '登录并继续' : '登录' }}</el-button>
        <div v-if="assistLink && inWechat" class="wechat-hint">
          <strong>已在手机浏览器登录？</strong><br>
          点微信右上角「···」，选择「在浏览器打开」，可继续使用该浏览器的登录状态。
        </div>
      </form>
      <p v-if="loginError" class="err" role="alert">{{ loginError }}</p>
    </section>
  </div>

  <!-- 主界面 -->
  <el-container v-else class="app-shell" :class="{ 'phone-shell': phone && !me.temporary }" style="height: 100vh">
    <template v-if="phone && !me.temporary">
      <div class="phone-top">
        <button aria-label="导航菜单" :aria-expanded="phoneMenu" @click="phoneMenu = !phoneMenu">{{ phoneMenu ? '×' : '☰' }}</button>
        <b>Quamm TRES</b>
        <PhoneAssist :email="me.email" :role="me.role" :from-link="assistLink" @link-read="assistLink = false" />
      </div>
      <button v-if="phoneMenu" class="phone-mask" aria-label="收起导航" @click="phoneMenu = false"></button>
    </template>
    <el-aside width="200px" class="app-aside" :class="{ expanded: phoneMenu }" style="border-right: 1px solid #eee; display: flex; flex-direction: column">
      <div class="app-brand">
        <span class="app-brand-name">Quamm TRES</span>
        <span
          class="title-version"
          :title="versionLabel.title || (versionLoadState !== 'ok' ? '点击重试' : undefined)"
          @click="retryVersionInfo"
        >{{ versionLabel.text }}</span>
      </div>
      <el-menu :default-active="active === 'device' ? 'devices' : active" @select="switchPage" style="flex: 1; min-width: 0">
        <el-menu-item v-for="p in pages.filter(x => (!x.admin || me.role === 'admin') && (!me.temporary || !x.tokenOnly))" :key="p.key" :index="p.key">{{ p.label }}</el-menu-item>
      </el-menu>
      <a class="feedback-entry" :href="feedbackUrl" target="_blank" rel="noopener">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" aria-hidden="true">
          <path d="M5 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-6 4V6a2 2 0 0 1 2-2Z"/><path d="M7 9h10M7 13h6"/>
        </svg>问题反馈<span aria-hidden="true">↗</span>
      </a>
      <div class="user-box">
        <el-tag v-if="me.temporary" type="warning" size="small">临时登录</el-tag>
        <template v-if="userDisplay.showName">
          <div class="user-name">{{ userDisplay.name }}</div>
          <div class="user-email" :title="userDisplay.email">{{ userDisplay.email }}</div>
        </template>
        <div v-else class="user-email user-email-only" :title="userDisplay.email">{{ userDisplay.email }}</div>
        <el-tag size="small" :type="me.role === 'admin' ? 'danger' : 'info'" style="margin-top: 6px">{{ me.role }}</el-tag>
        <el-button size="small" style="margin-top: 8px; width: 100%" @click="doLogout">退出登录</el-button>
      </div>
    </el-aside>

    <el-main class="app-main">
      <!-- 设备中心（默认页；旧看板路由已重定向至此） -->
      <div v-if="active === 'devices'">
        <div class="device-status-bar">
          <span>
            上次全量巡检 {{ dashboard && dashboard.last_patrol ? formatLocalHm(dashboard.last_patrol.ended_at) : '—' }}
            · 最近快轮询 {{ dashboard && dashboard.last_recover_patrol ? formatLocalHm(dashboard.last_recover_patrol.ended_at) : '—' }}
          </span>
          <el-button v-if="me.role === 'admin'" size="small" link type="primary" :loading="patrolBusy" @click="triggerPatrolNow">立即巡检</el-button>
          <el-button v-else size="small" link type="primary" :loading="patrolBusy" @click="triggerPatrolNow">刷新状态</el-button>
        </div>
        <!-- 统计卡：≥1400 七列一排 / 1100–1400 四列 / 800–1100 三列 / &lt;800 两列；浅色卡 -->
        <div class="device-stats-grid">
          <el-card shadow="never" class="ov-card" :class="{ 'is-active': statsFilter === 'all' }" @click="toggleStatsFilter('all')">
            <div class="ov-label">设备总量</div>
            <div class="ov-num ov-total">{{ deviceTotals.total }}</div>
            <div class="ov-sub ov-sub-spacer">&nbsp;</div>
          </el-card>
          <el-card shadow="never" class="ov-card" :class="{ 'is-active': statsFilter === 'online' }" @click="toggleStatsFilter('online')">
            <div class="ov-label">在线</div>
            <div class="ov-num ov-online">{{ deviceTotals.online }}</div>
            <div class="ov-sub ov-sub-spacer">&nbsp;</div>
          </el-card>
          <el-card shadow="never" class="ov-card" :class="{ 'is-active': statsFilter === 'offline' }" @click="toggleStatsFilter('offline')">
            <div class="ov-label">离线</div>
            <div class="ov-num ov-offline">{{ deviceTotals.offline }}</div>
            <div class="ov-sub ov-sub-spacer">&nbsp;</div>
          </el-card>
          <el-card shadow="never" class="ov-card" :class="{ 'is-active': statsFilter === 'pending' }" @click="toggleStatsFilter('pending')">
            <div class="ov-label">待检</div>
            <div class="ov-num ov-pending">{{ deviceTotals.pending }}</div>
            <div class="ov-sub ov-sub-spacer">&nbsp;</div>
          </el-card>
          <el-card shadow="never" class="ov-card" :class="{ 'is-active': statsFilter === 'occupied' }" @click="toggleStatsFilter('occupied')">
            <div class="ov-label">已分配</div>
            <div class="ov-num ov-allocated">{{ deviceTotals.occupied }}</div>
            <div class="ov-sub ov-sub-spacer">&nbsp;</div>
          </el-card>
          <el-card shadow="never" class="ov-card" :class="{ 'is-active': statsFilter === 'available' }" @click="toggleStatsFilter('available')">
            <div class="ov-label">空闲</div>
            <div class="ov-num ov-idle">{{ deviceTotals.available }}</div>
            <div class="ov-sub ov-sub-spacer">&nbsp;</div>
          </el-card>
          <el-card shadow="never" class="ov-card ov-card-comres" @click="switchPage('wirelog')">
            <div class="ov-label">串口资源</div>
            <div class="ov-num ov-comres">{{ comresPortStats.total }}</div>
            <div class="ov-sub">在池 {{ comresPortStats.pool }}</div>
          </el-card>
        </div>
        <div v-if="productChips.length" class="product-chips">
          <button
            v-for="c in visibleProductChips"
            :key="c.type == null ? '__all_chip__' : c.type"
            type="button"
            class="product-chip"
            :class="{ 'is-active': isProductChipActive(c) }"
            :title="c.tooltip || c.label"
            @click="onProductChipClick(c)"
          >{{ c.label }}</button>
          <el-dropdown
            v-if="overflowProductChips.length"
            trigger="click"
            @command="onOverflowChipCommand"
          >
            <button type="button" class="product-chip product-chip-more">
              更多类型 ▾
            </button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item
                  v-for="c in overflowProductChips"
                  :key="c.type"
                  :command="c.type"
                  :title="c.tooltip || c.label"
                  :class="{ 'is-active-item': selectedDeviceType === c.type }"
                >{{ c.label }}</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
        <!-- 概况 -->
        <div v-if="!selectedDeviceType">
          <div style="display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; margin-top: 8px">
            <div style="display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap">
              <h2 style="margin: 0">设备中心</h2>
              <span style="color: #909399; font-size: 12px">登记新设备：探测 → 确认注册（两步）</span>
            </div>
            <div style="display: flex; gap: 8px; flex-wrap: wrap">
              <el-button v-if="me.role === 'admin'" plain @click="openTombDialog">忽略名单</el-button>
              <el-button type="primary" @click="openDeviceAdd('')">＋ 添加设备</el-button>
            </div>
          </div>

          <p style="color: #909399; margin: 12px 0 8px">共 {{ deviceOverview.length + 1 }} 个品类，点击卡片或上方机型 chip 查看明细。</p>
          <el-row :gutter="12">
            <el-col :span="8" :xs="24" :sm="12" :md="8" style="margin-bottom: 12px">
              <DebugResources :api="api" :admin="me?.role === 'admin'" @open="openDeviceType('__debug__')" />
            </el-col>
            <el-col v-for="g in deviceOverview" :key="g.type" :span="8" :xs="24" :sm="12" :md="8" style="margin-bottom: 12px">
              <el-card shadow="hover" class="cat-card" @click="openDeviceType(g.type)">
                <div style="display: flex; align-items: center; justify-content: space-between">
                  <span class="cat-name" style="font-weight: 700; font-size: 15px">{{ g.label || g.type }}</span>
                  <el-tag size="small" type="info">共 {{ g.count }}</el-tag>
                </div>
                <div style="display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap">
                  <el-tag size="small" type="success">可用 {{ g.available }}</el-tag>
                  <el-tag size="small" type="warning">占用 {{ g.occupied }}</el-tag>
                  <el-tag size="small" type="danger">离线 {{ g.offline }}</el-tag>
                  <el-tag v-if="g.pending" size="small" type="info">待检 {{ g.pending }}</el-tag>
                </div>
              </el-card>
            </el-col>
          </el-row>

        </div>

        <DebugResources v-else-if="selectedDeviceType === '__debug__'" detail :api="api" :initial-search="deviceSearch"
          :admin="me?.role === 'admin'" @back="backToOverview" />
        <!-- 品类详情 -->
        <div v-else>
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <el-button size="small" @click="backToOverview">返回概况</el-button>
            <h2 style="margin: 0">{{ detailTitle }}</h2>
            <el-tag size="small" type="info">共 {{ detailCounts.all }} 台</el-tag>
            <el-button size="small" plain :loading="cfgAuditBusy" @click="showConfigAudit">配置体检</el-button>
            <span v-if="selectedDeviceType === UNCLASSIFIED">串口自动发现的设备确认品类后才能申请。请先处理重复登记。</span>
            <el-button v-else type="primary" style="margin-left: auto"
              @click="openDeviceAdd(prefillType)">＋ 添加 {{ detailTitle }} 设备</el-button>
          </div>
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; margin: 10px 0">
            <el-tabs v-model="detailStatusTab" style="flex: 1; min-width: 280px" @tab-change="onDetailStatusTabChange">
              <el-tab-pane :label="'全部(' + detailCounts.all + ')'" name="all" />
              <el-tab-pane :label="'占用(' + detailCounts.occupied + ')'" name="occupied" />
              <el-tab-pane :label="'可用(' + detailCounts.available + ')'" name="available" />
              <el-tab-pane :label="'离线(' + detailCounts.offline + ')'" name="offline" />
              <el-tab-pane :label="'待检(' + detailCounts.pending + ')'" name="pending" />
            </el-tabs>
            <div class="detail-tools">
              <el-button v-if="me.role === 'admin'" size="small" :loading="probeBatchBusy === 'pending'"
                :disabled="!detailCounts.pending" @click="probeBatch('pending')">探测待检({{ detailCounts.pending }})</el-button>
              <el-button v-if="me.role === 'admin'" size="small" :loading="probeBatchBusy === 'offline'"
                :disabled="!detailCounts.offline" @click="probeBatch('offline')">探测离线({{ detailCounts.offline }})</el-button>
              <el-select v-model="detailOsKindFilter" size="small" style="width: 140px" placeholder="固件类型">
                <el-option label="全部固件" value="all" />
                <el-option label="XOS" value="linux_xos" />
                <el-option label="Android" value="android" />
                <el-option label="NuttX" value="nuttx" />
                <el-option label="RT-Thread" value="rtthread" />
                <el-option label="Linux(非XOS)" value="linux" />
                <el-option label="待识别" value="unknown" />
              </el-select>
              <el-select v-model="detailFwFamilyFilter" size="small" style="width: 180px" placeholder="品类">
                <el-option label="全部品类" value="all" />
                <el-option
                  v-for="f in fwFamilyFilterOptions"
                  :key="f.key"
                  :label="`${f.label} (${f.count})`"
                  :value="f.key"
                />
              </el-select>
              <el-input v-model="deviceSearch" placeholder="搜索 ID / 名称 / 位置 / 责任人 / ADB" clearable class="device-search" />
              <span v-if="deviceSearch.trim()" class="search-match">匹配 {{ detailFilteredDevices.length }} 台</span>
            </div>
          </div>
          <div class="device-table-wrap">
          <el-table v-if="detailFilteredDevices.length" :data="detailDevices" border size="small" class="device-table" height="min(70vh, 640px)" @sort-change="onDeviceSortChange">
            <el-table-column label="操作" :width="selectedDeviceType === UNCLASSIFIED ? 320 : 260">
              <template #default="{ row }">
                <el-button v-if="canProbeDevice()" link type="primary" size="small"
                  :loading="probeBusy === row.device_id" @click="probeOne(row)">探测</el-button>
                <el-tooltip content="单独重新识别固件" placement="top">
                  <el-button v-if="canProbeDevice()" link type="primary" size="small"
                    :loading="probeOsBusy === row.device_id" @click="probeOsOne(row)">固件</el-button>
                </el-tooltip>
                <el-button v-if="canEditDevice(row)" link type="primary" size="small" @click="openDeviceEdit(row)">编辑</el-button>
                <el-tooltip
                  :disabled="!!row.serial_openable"
                  content="该设备当前无可用串口（未绑定或不可达）"
                  placement="top">
                  <span style="display:inline-block">
                    <el-button link type="primary" size="small"
                      :disabled="!row.serial_openable"
                      @click="openDeviceWlBindings(row)">串口</el-button>
                  </span>
                </el-tooltip>
                <el-button v-if="canManageWirelogAssociation()" link type="primary" size="small"
                  @click="openWirelogAssociation(row)">接线</el-button>
                <template v-if="me.role === 'admin' && isComresPlaceholder(row)">
                  <el-button link type="danger" size="small" @click="ignoreDeviceByIdentity(row)">忽略此设备</el-button>
                  <el-button link type="warning" size="small"
                    :disabled="!(row.eng_config && row.eng_config.comres_origin && row.eng_config.comres_origin.node_id)"
                    @click="ignoreDevicePort(row)">忽略此端口</el-button>
                </template>
                <el-button v-else-if="me.role === 'admin'" link type="danger" size="small" @click="removeDevice(row)">移除</el-button>
              </template>
            </el-table-column>
            <el-table-column v-if="selectedDeviceType === UNCLASSIFIED" label="身份确认" width="298">
              <template #default="{ row }">
                <div style="font-size:12px;color:var(--el-text-color-secondary)">
                  {{ row.register_channel === 'comres_tcp' ? '串口发现' : row.register_channel }}
                  {{ row.review ? formatLocal(row.review.created_at) : '' }}
                </div>
                <template v-if="row.review?.duplicates.length">
                  <div style="color:var(--el-color-warning-dark-2)">疑似重复 · {{ reviewTarget(row)?.model_class }} {{ row.review.duplicates.join('、') }}</div>
                  <el-button v-if="me.role === 'admin' && reviewTarget(row)" link type="primary"
                    :disabled="reviewBusy" @click="resolveReview(row, reviewTarget(row))">核实并合并</el-button>
                </template>
                <template v-else-if="row.review">
                  <div>{{ row.review.basis }}{{ row.review.candidates.length ? ' · 推荐 ' + row.review.candidates.join('、') : '' }}</div>
                  <div v-if="me.role === 'admin'" style="display:flex;gap:6px;align-items:center">
                    <el-select v-model="reviewChoice[row.device_id]" size="small" filterable placeholder="选择品类" style="width:164px">
                      <el-option v-for="p in enabledProductTypes" :key="p.type_code" :value="p.type_code"
                        :label="p.type_code + (row.review.candidates.includes(p.type_code) ? '（推荐）' : '')" />
                    </el-select>
                    <el-button size="small" type="primary" :disabled="reviewBusy || !reviewChoice[row.device_id]"
                      @click="resolveReview(row, null)">确认归类</el-button>
                  </div>
                </template>
              </template>
            </el-table-column>
            <el-table-column prop="device_id" label="ID" width="115" show-overflow-tooltip>
              <template #default="{ row }">
                <EntityId :id="row.device_id" kind="device" link @open="openDevicePageFromList(row)" />
              </template>
            </el-table-column>
            <el-table-column prop="display_name" label="名称" width="160" show-overflow-tooltip>
              <template #default="{ row }">
                <EntityName :name="row.display_name" :device-id="row.device_id" link @open="openDevicePageFromList(row)" />
                <el-tooltip v-if="isComresPlaceholder(row)" :content="comresOriginTip(row)" placement="top">
                  <el-tag size="small" type="info" effect="plain" style="margin-left:6px;vertical-align:middle">自动占位</el-tag>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column prop="position_code" label="位置" width="85" show-overflow-tooltip />
            <el-table-column prop="owner" label="责任人" width="85" show-overflow-tooltip />
            <el-table-column prop="register_agent" label="Agent" width="115" show-overflow-tooltip>
              <template #default="{ row }">{{ row.register_agent || '-' }}</template>
            </el-table-column>
            <el-table-column prop="health_level" label="健康" width="55" />
            <el-table-column label="配置" width="160">
              <template #default="{ row }">
                <el-tooltip v-if="cfgCellLabel(row)"
                  :content="cfgTooltip(row.config, row)" placement="top">
                  <el-tag size="small"
                    :type="(row.config && row.config.baseline && ['ahead', 'different_line', 'unparsable'].includes(row.config.baseline.verdict))
                      ? 'info'
                      : (cfgEffectiveState(row) === 'fingerprinted' ? cfgTagType(row.config.verdict) : 'info')"
                    :effect="(cfgEffectiveState(row) === 'legacy' || cfgEffectiveState(row) === 'not_applicable' || cfgEffectiveState(row) === 'unknown') ? 'plain' : 'light'">
                    {{ cfgCellLabel(row) }}
                  </el-tag>
                </el-tooltip>
                <span v-else style="color: #c0c4cc">-</span>
                <el-tooltip
                  v-if="baselineBadge(row)"
                  :content="baselineTooltipLine(row.config)"
                  placement="top"
                >
                  <el-tag
                    size="small"
                    :type="baselineBadge(row).type"
                    :effect="baselineBadge(row).type === 'info' ? 'plain' : 'light'"
                    style="margin-left:4px"
                  >{{ baselineBadge(row).label }}</el-tag>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="固件" min-width="200">
              <template #default="{ row }">
                <el-tooltip :content="row.fw_family_label || firmwareCellText(row)" placement="top">
                  <el-tag
                    size="small"
                    :type="osKindTagType(row.os_kind)"
                    :effect="firmwareCellGrey(row) ? 'plain' : 'light'"
                    :style="firmwareCellGrey(row) ? 'color:#909399;border-color:#dcdfe6' : ''"
                  >{{ firmwareCellText(row) }}</el-tag>
                </el-tooltip>
                <el-tooltip
                  v-if="sharedVersionDeviceIds.has(row.device_id)"
                  content="版本串相同但品类不同"
                  placement="top"
                >
                  <el-tag size="small" type="warning" effect="plain" style="margin-left:4px">同版跨品类</el-tag>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="110">
              <template #default="{ row }">
                <el-tag size="small" :type="statusTag[row.status] || 'info'"
                  :effect="row.status === 'ignored' ? 'plain' : 'light'">{{ statusText(row) }}</el-tag>
                <el-tooltip v-if="row.locked" :content="'已锁定' + (row.locked_reason ? '：' + row.locked_reason : '') + (row.locked_by ? '（' + row.locked_by + '）' : '')" placement="top">
                  <el-tag size="small" type="warning" style="margin-left: 4px">锁定</el-tag>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="电源" width="110">
              <template #default="{ row }">
                <template v-if="listPowerN(row) == null">
                  <span style="color:#c0c4cc">-</span>
                </template>
                <el-popover
                  v-else
                  placement="bottom-start"
                  :width="420"
                  trigger="click"
                  @show="onListPowerPopoverShow(row)"
                >
                  <template #reference>
                    <el-tag
                      v-if="listPowerN(row) > 0"
                      size="small"
                      type="success"
                      style="cursor:pointer"
                      @click.stop
                    >电源 {{ listPowerN(row) }}</el-tag>
                    <el-tag
                      v-else
                      size="small"
                      type="info"
                      effect="plain"
                      style="cursor:pointer"
                      @click.stop
                    >无电源</el-tag>
                  </template>
                  <div class="list-power-pop" @click.stop>
                    <template v-if="listPowerN(row) === 0">
                      <el-empty description="该设备未绑定电源通道" :image-size="48">
                        <el-button
                          v-if="me.role === 'admin'"
                          size="small"
                          type="primary"
                          @click="openDevicePageFromList(row)"
                        >去设备页绑定</el-button>
                      </el-empty>
                    </template>
                    <template v-else>
                      <div v-if="listPowerCache(row.device_id).loading" style="padding:12px;color:#909399;font-size:12px">加载中…</div>
                      <div v-else-if="listPowerCache(row.device_id).error" style="padding:8px;color:#f56c6c;font-size:12px">
                        {{ listPowerCache(row.device_id).error }}
                      </div>
                      <div v-else-if="!(listPowerCache(row.device_id).items || []).length">
                        <el-empty description="暂无电源能力项" :image-size="40" />
                      </div>
                      <div v-else>
                        <div
                          v-for="it in listPowerCache(row.device_id).items"
                          :key="it.id || listPowerItemTitle(it)"
                          class="list-power-item"
                          style="margin-bottom:10px;padding-bottom:8px;border-bottom:1px solid #ebeef5"
                        >
                          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;margin-bottom:6px">
                            <span style="font-size:12px;word-break:break-all">{{ listPowerItemTitle(it) }}</span>
                            <el-tag size="small" :type="capStatusTagType(it)">{{ capStatusLabel(it) }}</el-tag>
                          </div>
                          <el-tooltip
                            :content="row.holder_email ? ('已被 ' + row.holder_email + ' 租用，不可操作') : '需持有目标设备租约'"
                            :disabled="!listPowerLeaseBlocked(row)"
                            placement="top"
                          >
                            <span style="display:inline-flex;flex-wrap:wrap;align-items:center;gap:4px">
                              <el-button
                                size="small"
                                type="success"
                                :loading="deviceIsActionBusy('list:' + row.device_id + ':' + (it.id || 'cap'), '*')"
                                :disabled="listPowerLeaseBlocked(row) || deviceIsActionBusy('list:' + row.device_id + ':' + (it.id || 'cap'), '*')"
                                @click.stop="doListCapPower(row, it, 'power_on')"
                              >开</el-button>
                              <el-button
                                size="small"
                                type="warning"
                                :loading="deviceIsActionBusy('list:' + row.device_id + ':' + (it.id || 'cap'), '*')"
                                :disabled="listPowerLeaseBlocked(row) || deviceIsActionBusy('list:' + row.device_id + ':' + (it.id || 'cap'), '*')"
                                @click.stop="doListCapPower(row, it, 'power_off')"
                              >关</el-button>
                              <el-button
                                size="small"
                                :loading="deviceIsActionBusy('list:' + row.device_id + ':' + (it.id || 'cap'), '*')"
                                :disabled="listPowerLeaseBlocked(row) || deviceIsActionBusy('list:' + row.device_id + ':' + (it.id || 'cap'), '*')"
                                @click.stop="doListCapPower(row, it, 'power_cycle')"
                              >重启</el-button>
                              <el-button
                                v-if="deviceFailPhase('list:' + row.device_id + ':' + (it.id || 'cap'), '*') === 'power_on'"
                                size="small"
                                type="danger"
                                plain
                                :disabled="listPowerLeaseBlocked(row)"
                                @click.stop="doListCapPower(row, it, 'power_on')"
                              >补偿开</el-button>
                            </span>
                          </el-tooltip>
                        </div>
                        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:4px">
                          <span class="comres-muted" style="font-size:11px">hold</span>
                          <el-input-number
                            size="small"
                            v-model="listPowerHoldMs"
                            :min="500"
                            :max="30000"
                            :step="500"
                            controls-position="right"
                            style="width:110px"
                          />
                          <span class="comres-muted" style="font-size:11px">ms</span>
                        </div>
                      </div>
                      <div style="margin-top:10px;display:flex;gap:12px;flex-wrap:wrap">
                        <el-button size="small" link type="primary" @click.stop="openDevicePageFromList(row)">查看设备页</el-button>
                        <el-button
                          v-if="me.role === 'admin'"
                          size="small"
                          link
                          type="primary"
                          @click.stop="openDevicePageFromList(row)"
                        >去绑定</el-button>
                      </div>
                    </template>
                  </div>
                </el-popover>
              </template>
            </el-table-column>
            <el-table-column label="占用者" width="135" show-overflow-tooltip>
              <template #default="{ row }">
                <span v-if="row.holder_email">{{ row.holder_email }}</span>
                <span v-else style="color: #c0c4cc">-</span>
              </template>
            </el-table-column>
            <el-table-column prop="adb_address" label="ADB" width="135" show-overflow-tooltip>
              <template #default="{ row }"><span class="mono">{{ row.adb_address }}</span></template>
            </el-table-column>
            <el-table-column label="共享" width="90">
              <template #default="{ row }">
                <el-tooltip v-if="row.share_scope === 'restricted'"
                  :content="(row.allowed_emails || []).concat(row.allowed_agent_labels || []).join('，') || '受限'" placement="top">
                  <el-tag size="small" type="warning">受限</el-tag>
                </el-tooltip>
                <el-tag v-else-if="row.share_scope === 'private'" size="small" type="danger">独享</el-tag>
                <el-tag v-else size="small" type="success">公共</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="最近探测" prop="last_probe_at" width="110" sortable="custom">
              <template #default="{ row }">
                <el-tooltip :content="deviceProbeAt(row) ? formatLocal(deviceProbeAt(row)) : '从未探测'" placement="top">
                  <span>{{ formatRelative(deviceProbeAt(row)) }}</span>
                </el-tooltip>
              </template>
            </el-table-column>
          </el-table>
          </div>
          <el-empty v-if="!detailFilteredDevices.length" :description="emptyDetailText">
              <el-button
                v-if="detailStatusTab !== 'all' || deviceSearch.trim()"
                size="small"
                type="primary"
                plain
                @click="showAllInDetail"
              >查看全部 {{ detailCounts.all }} 台</el-button>
              <el-button
                v-if="!detailCounts.all"
                type="primary"
                style="margin-left: 8px"
                @click="openDeviceAdd(prefillType)"
              >{{ prefillType ? '＋ 添加 ' + prefillType + ' 设备' : '＋ 添加设备' }}</el-button>
            </el-empty>
          <div v-if="detailFilteredDevices.length" class="detail-pager">
            <span class="detail-range">共 {{ detailFilteredDevices.length }} 台，第 {{ detailRangeStart }}-{{ detailRangeEnd }} 台</span>
            <el-pagination
              v-model:current-page="detailPage"
              v-model:page-size="detailPageSize"
              :page-sizes="[25, 50, 100]"
              :total="detailFilteredDevices.length"
              layout="sizes, prev, pager, next, jumper"
              background
            />
          </div>
        </div>
      </div>

      <!-- PT3b：设备独立详情页 #/device/{id} -->
      <div v-else-if="active === 'device'" class="dev-page" v-loading="devicePageLoading">
        <div class="dev-head">
          <div class="dev-head-left">
            <el-button size="small" @click="backToDeviceCenter">← 返回设备中心</el-button>
            <template v-if="devicePage">
              <h2 class="dev-title">{{ devicePage.display_name || devicePage.device_id }}</h2>
              <span class="kv-mono">{{ devicePage.device_id }}</span>
              <el-tag size="small" :type="statusTag[devicePage.status] || 'info'">{{ devicePage.status }}</el-tag>
              <el-tag size="small" type="info">健康 {{ devicePage.health_level || '—' }}</el-tag>
              <el-tag v-if="devicePageNodeName" size="small" effect="plain">{{ devicePageNodeName }}</el-tag>
              <span class="dev-owner">责任人 {{ devicePage.owner || '—' }}</span>
            </template>
            <template v-else-if="!devicePageLoading">
              <h2 class="dev-title">设备详情</h2>
              <span class="kv-mono">{{ devicePageId }}</span>
            </template>
          </div>
          <div v-if="devicePage" class="dev-head-actions">
            <el-button v-if="canProbeDevice()" size="small" type="primary"
              :loading="probeBusy === devicePage.device_id" @click="probeOne(devicePage)">探测</el-button>
            <el-tooltip content="单独重新识别固件" placement="top">
              <el-button v-if="canProbeDevice()" size="small"
                :loading="probeOsBusy === devicePage.device_id" @click="probeOsOne(devicePage)">识别固件</el-button>
            </el-tooltip>
            <el-button v-if="me.role === 'admin'" size="small"
              :loading="screenshotBusy === devicePage.device_id" @click="takeScreenshot(devicePage)">截图</el-button>
            <el-button v-if="me.role === 'admin'" size="small"
              @click="openScreenshotHistory(devicePage)">记录</el-button>
            <el-button size="small" :disabled="!devicePage.serial_openable"
              @click="openDeviceWlBindings(devicePage)">串口控制台</el-button>
            <el-button v-if="canManageWirelogAssociation()" size="small"
              @click="openWirelogAssociation(devicePage)">接线</el-button>
            <el-button v-if="me.role === 'admin' && isComresPlaceholder(devicePage)" size="small" type="danger"
              @click="ignoreDeviceByIdentity(devicePage)">忽略此设备（按 MAC/SN）</el-button>
            <el-button v-if="me.role === 'admin' && isComresPlaceholder(devicePage)" size="small" type="warning"
              :disabled="!(devicePage.eng_config && devicePage.eng_config.comres_origin && devicePage.eng_config.comres_origin.node_id)"
              @click="ignoreDevicePort(devicePage)">忽略此端口</el-button>
            <el-button v-if="me.role === 'admin' && isComresPlaceholder(devicePage)" size="small" type="danger"
              @click="purgeDevice(devicePage)">彻底移除</el-button>
            <el-button size="small" :loading="devicePageLoading || deviceCapsLoading || deviceSerialLoading || devicePowerLoading"
              @click="refreshDevicePage">刷新</el-button>
          </div>
        </div>

        <el-empty v-if="!devicePage && !devicePageLoading"
          :description="devicePageError || '设备不存在或已移除'">
          <el-button type="primary" @click="backToDeviceCenter">返回设备中心</el-button>
        </el-empty>

        <el-row v-else-if="devicePage" :gutter="16">
          <el-col :xs="24" :sm="24" :md="16">
            <el-card shadow="never" class="dev-section">
              <template #header><span>指纹</span></template>
              <el-descriptions :column="3" border size="small" class="dev-desc">
                <el-descriptions-item label="设备 ID"><span class="kv-mono">{{ devicePage.device_id }}</span></el-descriptions-item>
                <el-descriptions-item label="名称">{{ devicePage.display_name || '—' }}</el-descriptions-item>
                <el-descriptions-item label="机型">{{ devicePage.model_class || '—' }}</el-descriptions-item>
                <el-descriptions-item label="SN" :span="3"><span class="kv-mono" style="overflow-wrap:anywhere">{{ devicePage.sn || '—' }}</span></el-descriptions-item>
                <el-descriptions-item label="节点">{{ devicePageNodeName || '—' }}</el-descriptions-item>
                <el-descriptions-item label="位置">{{ devicePage.position_code || '—' }}</el-descriptions-item>
                <el-descriptions-item label="责任人">{{ devicePage.owner || '—' }}</el-descriptions-item>
                <el-descriptions-item label="Agent">{{ devicePage.register_agent || '—' }}</el-descriptions-item>
                <el-descriptions-item label="ADB"><span class="kv-mono">{{ devicePage.adb_address || '—' }}</span></el-descriptions-item>
                <el-descriptions-item label="IP"><span class="kv-mono">{{ devicePageIp(devicePage) }}</span></el-descriptions-item>
                <el-descriptions-item label="状态">
                  <el-tag size="small" :type="statusTag[devicePage.status] || 'info'">{{ devicePage.status }}</el-tag>
                </el-descriptions-item>
                <el-descriptions-item label="健康">{{ devicePage.health_level || '—' }}</el-descriptions-item>
                <el-descriptions-item label="共享">{{ devicePage.share_scope || '—' }}</el-descriptions-item>
                <el-descriptions-item label="锁定">
                  <template v-if="devicePage.locked">
                    <el-tag size="small" type="warning">锁定</el-tag>
                    <span v-if="devicePage.locked_reason" style="margin-left:6px">{{ devicePage.locked_reason }}</span>
                  </template>
                  <span v-else>—</span>
                </el-descriptions-item>
                <el-descriptions-item label="最近探测">{{ devicePage.last_probe_at ? formatLocal(devicePage.last_probe_at) : '从未探测' }}</el-descriptions-item>
                <el-descriptions-item v-if="devicePage.last_probe_error" label="上次探测失败原因">
                  <span style="color:#f56c6c">{{ devicePage.last_probe_error }}</span>
                </el-descriptions-item>
                <el-descriptions-item label="配置指纹">
                  <el-tooltip v-if="cfgCellLabel(devicePage)"
                    :content="cfgTooltip(devicePage.config, devicePage)" placement="top">
                    <el-tag size="small"
                      :type="cfgEffectiveState(devicePage) === 'fingerprinted' ? cfgTagType(devicePage.config.verdict) : 'info'"
                      :effect="(cfgEffectiveState(devicePage) === 'legacy' || cfgEffectiveState(devicePage) === 'not_applicable' || cfgEffectiveState(devicePage) === 'unknown') ? 'plain' : 'light'">
                      {{ cfgCellLabel(devicePage) }}
                      <span v-if="cfgEffectiveState(devicePage) === 'fingerprinted' && devicePage.os_kind !== 'android' && devicePage.config.verdict">
                        · {{ devicePage.config.verdict }}
                      </span>
                    </el-tag>
                  </el-tooltip>
                  <span v-else style="color:#c0c4cc">—</span>
                </el-descriptions-item>
                <el-descriptions-item label="固件类型">
                  <el-tag
                    size="small"
                    :type="osKindTagType(devicePage.os_kind)"
                    :effect="(!devicePage.os_kind || devicePage.os_kind === 'unknown') ? 'plain' : 'light'"
                  >{{ firmwareCellText(devicePage) }}</el-tag>
                  <span v-if="devicePage.os_kind_source" class="comres-muted" style="margin-left:8px;font-size:12px">
                    来源 {{ devicePage.os_kind_source }}
                  </span>
                  <el-tag
                    v-if="sharedVersionDeviceIds.has(devicePage.device_id)"
                    size="small" type="warning" effect="plain" style="margin-left:8px"
                  >同版跨品类</el-tag>
                </el-descriptions-item>
                <el-descriptions-item label="原始版本">{{ devicePage.os_version || '—' }}</el-descriptions-item>
                <el-descriptions-item label="归一化版本">{{ devicePage.firmware_version || '—' }}</el-descriptions-item>
              </el-descriptions>
              <section v-if="devicePage.network_identity?.manual" style="margin-top:16px">
                <strong>端侧人工矫正</strong>
                <el-descriptions :column="2" border size="small">
                  <el-descriptions-item v-for="(value, key) in devicePage.network_identity.manual" :key="key"
                    :label="({name:'名称', model:'型号', note:'备注', iface:'网卡', os:'系统', sn:'SN', mac:'MAC', ip:'IP', uname:'uname'})[key] || key">{{ value }}</el-descriptions-item>
                </el-descriptions>
              </section>
              <section v-if="devicePage.network_identity?.interfaces?.length" style="margin-top:16px">
                <strong>网络接口</strong>
                <span class="comres-muted" style="margin-left:10px">ADB 地址独立管理</span>
                <el-table :data="devicePage.network_identity.interfaces" size="small" style="margin-top:6px">
                  <el-table-column label="接口" width="85">
                    <template #default="{ row }">{{ row.iface || '—' }}</template>
                  </el-table-column>
                  <el-table-column prop="mac" label="MAC" min-width="150" />
                  <el-table-column label="观测 IP" min-width="125">
                    <template #default="{ row }">{{ row.ip || '—' }}</template>
                  </el-table-column>
                  <el-table-column label="身份" min-width="155">
                    <template #default="{ row }">
                      <el-tag size="small" :type="row.primary ? 'primary' : row.confirmed ? 'success' : 'info'">
                        {{ row.wired ? '按接线登记' : row.primary ? '主网卡' : row.confirmed ? '已确认别名' : '仅观测' }}
                      </el-tag>
                      <span v-if="row.local" class="comres-muted"> 本地管理地址</span>
                    </template>
                  </el-table-column>
                  <el-table-column v-if="me.role === 'admin'" width="105">
                    <template #default="{ row }">
                      <el-button v-if="!row.primary && row.confirmed" type="primary" link size="small"
                        :disabled="networkSaving" @click="updateNetworkIdentity('primary', row)">设为主网卡</el-button>
                      <el-button v-else-if="!row.wired && !row.confirmed && !devicePage.network_identity.candidates.length"
                        type="primary" link size="small" :disabled="networkSaving"
                        @click="updateNetworkIdentity('alias', row)">确认别名</el-button>
                    </template>
                  </el-table-column>
                </el-table>
                <el-alert v-for="peer in devicePage.network_identity.candidates" :key="peer.device_id"
                  style="margin-top:8px" type="warning" :closable="false" show-icon title="同一次探测命中其他设备，请核对">
                  <el-button link type="primary" @click="enterDevicePage(peer.device_id)">{{ peer.name || peer.device_id }}</el-button>
                  {{ peer.mac }} · {{ peer.ip || '无 IP' }} · {{ peer.status }}
                  <el-button v-if="me.role === 'admin' && (peer.placeholder || devicePage.network_identity.placeholder)"
                    size="small" :disabled="networkSaving" @click="updateNetworkIdentity('merge', peer)">合并设备</el-button>
                </el-alert>
              </section>
              <el-collapse style="margin-top:12px">
                <el-collapse-item name="fw-identity">
                  <template #title>
                    <span>固件身份</span>
                    <span class="comres-muted" style="margin-left:8px;font-size:12px">
                      {{ devicePage.fw_family_label || '未识别品类' }}
                    </span>
                  </template>
                  <el-descriptions :column="2" size="small" border>
                    <el-descriptions-item label="family">{{ devicePage.fw_family_label || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="family_key">
                      <span style="font-family:monospace;font-size:12px">{{ devicePage.fw_family_key || '—' }}</span>
                    </el-descriptions-item>
                    <el-descriptions-item label="build_key">
                      <span style="font-family:monospace;font-size:12px">{{ devicePage.fw_build_key || '—' }}</span>
                    </el-descriptions-item>
                    <el-descriptions-item label="binding">
                      <template v-if="bindingVerdict(devicePage)">
                        <el-tag
                          size="small"
                          :type="bindingVerdict(devicePage).verdict === 'ok' ? 'success' : (bindingVerdict(devicePage).verdict === 'mismatch' ? 'danger' : 'info')"
                        >{{ bindingVerdict(devicePage).verdict }}</el-tag>
                        <span class="comres-muted" style="margin-left:6px;font-size:12px">{{ bindingVerdict(devicePage).reason }}</span>
                      </template>
                      <span v-else>—</span>
                    </el-descriptions-item>
                    <el-descriptions-item label="product.brand">{{ devicePage.product_brand || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="product.device">{{ devicePage.product_device || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="product.name">{{ devicePage.product_name || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="product.model">{{ devicePage.product_model || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="board.platform">{{ devicePage.board_platform || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="board_id">{{ devicePage.board_id || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="os_sdk">{{ devicePage.os_sdk || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="build_config" :span="2">
                      <pre v-if="devicePage.build_config" style="margin:0;font-size:11px;white-space:pre-wrap">{{ typeof devicePage.build_config === 'string' ? devicePage.build_config : JSON.stringify(devicePage.build_config, null, 2) }}</pre>
                      <span v-else>—</span>
                    </el-descriptions-item>
                    <el-descriptions-item label="build-info" :span="2">
                      <pre v-if="devicePage.eng_config && devicePage.eng_config.build_info" style="margin:0;font-size:11px;white-space:pre-wrap">{{ JSON.stringify(devicePage.eng_config.build_info, null, 2) }}</pre>
                      <span v-else class="comres-muted">无 build-info（见 eng_config / 探测）</span>
                    </el-descriptions-item>
                  </el-descriptions>
                </el-collapse-item>
                <el-collapse-item name="probe-evidence">
                  <template #title>
                    <span>识别依据</span>
                    <span class="comres-muted" style="margin-left:8px;font-size:12px">
                      置信度 {{ devicePage.probe_confidence ?? 0 }}
                    </span>
                  </template>
                  <div v-if="!(devicePage.probe_evidence || []).length" class="comres-muted" style="font-size:12px">暂无识别证据</div>
                  <el-table
                    v-else
                    :data="devicePage.probe_evidence"
                    size="small"
                    border
                    style="width:100%"
                  >
                    <el-table-column prop="rule" label="规则" width="160" show-overflow-tooltip />
                    <el-table-column prop="cmd" label="命令" width="200" show-overflow-tooltip />
                    <el-table-column prop="snippet" label="片段" min-width="180" show-overflow-tooltip />
                    <el-table-column label="命中" width="70">
                      <template #default="{ row }">
                        <el-tag size="small" :type="row.hit ? 'success' : 'info'" :effect="row.hit ? 'light' : 'plain'">
                          {{ row.hit ? '是' : '否' }}
                        </el-tag>
                      </template>
                    </el-table-column>
                  </el-table>
                </el-collapse-item>
              </el-collapse>
            </el-card>
            <el-card shadow="never" class="dev-section" v-if="canManageWirelogAssociation()">
              <template #header>资源关联</template>
              <el-descriptions :column="1" size="small">
                <el-descriptions-item label="ADB">{{ devicePage.adb_address || '未配置' }}</el-descriptions-item>
                <el-descriptions-item label="串口">
                  {{ devicePage.serial_ports || 0 }} 路
                  <el-button link type="primary" @click="openWirelogAssociation(devicePage)">核对候选与接线</el-button>
                </el-descriptions-item>
                <el-descriptions-item label="电源">
                  {{ devicePowerBindSummary }}
                  <el-button link type="primary" @click="openDevicePowerBindings">管理通道</el-button>
                </el-descriptions-item>
              </el-descriptions>
            </el-card>

            <el-card shadow="never" class="dev-section" v-loading="deviceCapsLoading">
              <template #header>
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
                  <span>能力</span>
                  <span class="comres-muted" style="font-size:12px">
                    <template v-if="deviceCaps.enabled === false">已关闭</template>
                    <template v-else>revision {{ deviceCaps.revision || 0 }}</template>
                  </span>
                </div>
              </template>
              <el-empty v-if="deviceCaps.enabled === false" description="能力开关已关闭" :image-size="64" />
              <el-empty v-else-if="!(deviceCapsFlat || []).length" description="暂无能力项" :image-size="64" />
              <template v-else>
              <div v-if="deviceLeaseBanner()" class="cap-lease-bar" :class="'cap-lease-bar--' + deviceLeaseBanner().kind">
                <div class="cap-lease-bar-main">
                  <span>{{ deviceLeaseBanner().text }}</span>
                  <span v-if="deviceLeaseBanner().origin" class="cap-lease-origin">
                    来源：{{ leaseOriginLabel(deviceLeaseBanner().origin) }}
                  </span>
                </div>
                <div class="cap-lease-bar-actions">
                  <template v-if="deviceLeaseBanner().kind === 'none'">
                    <el-select v-model="deviceManualLeaseTtl" size="small" style="width: 110px">
                      <el-option
                        v-for="m in DEVICE_MANUAL_LEASE_TTLS"
                        :key="m"
                        :label="m + ' 分钟'"
                        :value="m"
                      />
                    </el-select>
                    <el-tooltip :content="'后端会夹到 lease_max=' + (settingsForm.lease_max_minutes || 240) + ' 分钟'" placement="top">
                      <el-button size="small" type="primary" plain :loading="leaseApplyBusy" @click="applyManualDeviceLease">
                        申请租约
                      </el-button>
                    </el-tooltip>
                  </template>
                  <template v-if="deviceLeaseBanner().kind === 'mine'">
                    <el-tooltip :content="leaseMaxTip() + ' · 到期 ' + formatLocal(deviceLeaseBanner().expiresAt)" placement="top">
                      <el-button size="small" type="primary" plain :loading="leaseRenewBusy" @click="renewMyDeviceLease">
                        续租 +30 分
                      </el-button>
                    </el-tooltip>
                    <el-button
                      size="small" type="danger" plain
                      :loading="leaseApplyBusy"
                      @click="releaseMyDeviceLease"
                    >释放</el-button>
                  </template>
                </div>
              </div>
              <el-row :gutter="12" class="cap-row">
                <el-col
                  v-for="it in deviceCapsFlat"
                  :key="it.id || (it.kind + '-' + (it.label || ''))"
                  :xs="24" :sm="8" :md="8" :lg="8"
                  class="cap-col"
                >
                  <div
                    class="cap-card cap-card--stretch"
                    :class="{
                      'cap-card--dim': !capActionsEnabled(it) || devicePowerLeaseBlocked(),
                      'cap-card--lease-blocked': devicePowerLeaseBlocked(),
                    }"
                  >
                    <div class="cap-card-head">
                      <div
                        v-if="it.kind === 'power' && (it.power_dev || capPowerMeta(it).power_dev)"
                        class="cap-card-title"
                      >
                        <span class="cap-card-name">{{ it.power_dev || capPowerMeta(it).power_dev }}</span>
                        <el-tag
                          v-if="(it.channel != null ? it.channel : capPowerMeta(it).channel) != null"
                          size="small"
                          type="info"
                          effect="plain"
                        >CH{{ it.channel != null ? it.channel : capPowerMeta(it).channel }}</el-tag>
                      </div>
                      <span v-else class="cap-card-name">{{ it.label || it.name || it.id || '—' }}</span>
                      <div class="cap-card-tags">
                        <el-tag size="small" effect="plain">{{ capKindLabel(it.kind) }}</el-tag>
                        <el-tag size="small" :type="capStatusTagType(it)">{{ capStatusLabel(it) }}</el-tag>
                      </div>
                    </div>
                    <div class="cap-card-row">
                      <span class="comres-muted">端点</span>
                      <el-tooltip :content="capEndpointText(it) || '—'" placement="top" :disabled="!capEndpointText(it)">
                        <span class="kv-mono cap-ep">{{ capEndpointText(it) || '—' }}</span>
                      </el-tooltip>
                    </div>
                    <div class="cap-card-row">
                      <span class="comres-muted">来源</span>
                      <span>{{ capSourceLabel(it) }}</span>
                    </div>
                    <div v-if="it.kind === 'serial.io' && capHealthText(it)" class="cap-card-row">
                      <span class="comres-muted">健康</span>
                      <span>{{ capHealthText(it) }}</span>
                    </div>
                    <div v-if="capHealthError(it)" class="cap-card-row">
                      <span class="comres-muted">上次探测失败原因</span>
                      <span style="color:#f56c6c">{{ capHealthError(it) }}</span>
                    </div>
                    <div v-if="it.kind === 'serial.io'" class="cap-card-row">
                      <span class="comres-muted">占用</span>
                      <el-tooltip
                        :content="capHolderText(it) || '空闲'"
                        placement="top"
                        :disabled="!capHolderText(it)"
                      >
                        <span :class="capHolderText(it) ? '' : 'comres-muted'">{{ capHolderText(it) || '—' }}</span>
                      </el-tooltip>
                    </div>
                    <div v-if="capConstraintOnly(it)" class="cap-card-row">
                      <span class="comres-muted">约束</span>
                      <span>{{ capConstraintOnly(it) }}</span>
                    </div>

                    <!-- 电源：唯一操作入口 -->
                    <template v-if="it.kind === 'power'">
                      <div class="cap-card-row">
                        <span class="comres-muted">重启间隔</span>
                        <span>{{ capRestartHoldText(it) }}</span>
                      </div>
                      <div class="cap-card-actions">
                        <el-button size="small" type="success"
                          :loading="deviceIsActionBusy(it.id, '*')"
                          :disabled="!capActionsEnabled(it) || deviceIsActionBusy(it.id, '*') || devicePowerLeaseBlocked()"
                          @click="doDeviceCapPower(it, 'power_on')">开</el-button>
                        <el-button size="small" type="warning"
                          :loading="deviceIsActionBusy(it.id, '*')"
                          :disabled="!capActionsEnabled(it) || deviceIsActionBusy(it.id, '*') || devicePowerLeaseBlocked()"
                          @click="doDeviceCapPower(it, 'power_off')">关</el-button>
                        <el-button size="small"
                          :loading="deviceIsActionBusy(it.id, '*')"
                          :disabled="!capActionsEnabled(it) || deviceIsActionBusy(it.id, '*') || devicePowerLeaseBlocked()"
                          @click="doDeviceCapPower(it, 'power_cycle')">重启</el-button>
                        <el-button v-if="deviceFailPhase(it.id, '*') === 'power_on'" size="small" type="danger" plain
                          :loading="deviceIsActionBusy(it.id, '*')"
                          :disabled="devicePowerLeaseBlocked()"
                          @click="doDeviceCapPower(it, 'power_on')">补偿开</el-button>
                      </div>
                      <el-collapse class="cap-detail-collapse">
                        <el-collapse-item title="详情" name="detail">
                          <div class="cap-card-row"><span class="comres-muted">已绑对象</span>
                            <span>{{ capPowerMeta(it).power_dev || '—' }}{{ capPowerMeta(it).channel != null ? (' CH' + capPowerMeta(it).channel) : '' }}</span>
                          </div>
                          <div class="cap-card-row"><span class="comres-muted">slot</span>
                            <span>{{ capPowerMeta(it).slot != null ? capPowerMeta(it).slot : '—' }}</span>
                          </div>
                          <div class="cap-card-row"><span class="comres-muted">位置</span>
                            <span>{{ capPowerMeta(it).location || '—' }}</span>
                          </div>
                          <div class="cap-card-row"><span class="comres-muted">来源</span>
                            <span>{{ capPowerMeta(it).source || '—' }}</span>
                          </div>
                          <div class="cap-card-row"><span class="comres-muted">enabled</span>
                            <span v-if="capPowerMeta(it).enabled === false">停用</span>
                            <span v-else-if="capPowerMeta(it).enabled === true">启用</span>
                            <span v-else>—</span>
                          </div>
                          <div class="cap-card-row cap-card-row--note">
                            <span class="comres-muted">备注</span>
                            <el-tooltip
                              :content="capPowerMeta(it).note"
                              placement="top"
                              :disabled="!capPowerMeta(it).note"
                            >
                              <span class="cap-note" :title="capPowerMeta(it).note || ''">{{ capPowerMeta(it).note || '—' }}</span>
                            </el-tooltip>
                          </div>
                        </el-collapse-item>
                      </el-collapse>
                    </template>

                    <!-- 串口：控制台 -->
                    <template v-else-if="it.kind === 'serial.io'">
                      <div class="cap-card-actions">
                        <el-tooltip
                          content="该端口未绑定节点"
                          placement="top"
                          :disabled="!!capSerialConsoleTarget(it)"
                        >
                          <span>
                            <el-button size="small" type="primary"
                              :disabled="!capSerialConsoleTarget(it) || devicePowerLeaseBlocked()"
                              @click="openCapSerialConsole(it)">控制台</el-button>
                          </span>
                        </el-tooltip>
                      </div>
                    </template>

                    <!-- ADB：调试区 -->
                    <template v-else-if="it.kind === 'adb'">
                      <div class="cap-card-actions">
                        <el-button size="small" type="primary"
                          :disabled="!capActionsEnabled(it) || devicePowerLeaseBlocked()"
                          @click="adbPanelOpen = !adbPanelOpen">{{ adbPanelOpen ? '收起调试' : 'ADB 调试' }}</el-button>
                      </div>
                      <div v-if="adbPanelOpen" class="adb-debug">
                        <div class="adb-quick">
                          <span class="comres-muted" style="font-size:11px">常用</span>
                          <el-button
                            v-for="q in ADB_QUICK_CMDS" :key="q.cmd" size="small" link type="primary"
                            @click="setAdbQuickCmd(q.cmd)">{{ q.label }}</el-button>
                        </div>
                        <el-input
                          v-model="adbCmd"
                          size="small"
                          placeholder="adb shell 命令，Enter 执行；↑/↓ 历史"
                          :disabled="adbBusy"
                          @keydown="onAdbCmdKeydown"
                        >
                          <template #append>
                            <el-button :loading="adbBusy" @click="runDeviceAdbExec({ command: adbCmd })">执行</el-button>
                          </template>
                        </el-input>
                        <div class="adb-toolbar">
                          <el-button size="small" link @click="clearAdbOut">清空</el-button>
                          <el-button size="small" link :disabled="!adbOut" @click="copyAdbOut">复制</el-button>
                          <el-checkbox
                            :model-value="adbKeepAnsi"
                            size="small"
                            :disabled="adbBusy"
                            @change="toggleAdbKeepAnsi"
                          >显示颜色</el-checkbox>
                        </div>
                        <p v-if="adbErr" class="adb-err">{{ adbErr }}</p>
                        <div v-if="adbOut" class="adb-out">
                          <div class="adb-out-meta">rc={{ adbOut.rc }} · {{ adbOut.duration_ms }}ms{{ adbOut.truncated ? ' · 已截断' : '' }}{{ adbOut.stripped === false ? ' · ANSI' : '' }}</div>
                          <pre class="adb-out-body" v-html="adbOutHtml"></pre>
                        </div>
                      </div>
                    </template>

                    <!-- mode 等其它 kind：保留动作按钮 -->
                    <template v-else>
                      <div v-if="capKindActions(it).length" class="cap-card-actions">
                        <el-button v-for="act in capKindActions(it)" :key="act.action_key" size="small"
                          :loading="deviceIsActionBusy(it.id, '*')"
                          :disabled="!capActionsEnabled(it) || deviceIsActionBusy(it.id, '*') || devicePowerLeaseBlocked()"
                          @click="doDeviceCapAction(it, act)">{{ act.display_name || act.action_key }}</el-button>
                      </div>
                    </template>
                  </div>
                </el-col>
              </el-row>
              </template>
            </el-card>

            <!-- 非 admin：电源绑定只读摘要 -->
            <el-card v-if="me.role !== 'admin'" shadow="never" class="dev-section"
              v-loading="devicePowerLoading">
              <template #header><span>电源绑定</span></template>
              <p class="comres-muted" style="margin:0;font-size:13px;line-height:1.5">{{ devicePowerBindSummary }}</p>
            </el-card>

            <!-- admin：电源配置（默认折叠） -->
            <el-card v-if="me.role === 'admin'" shadow="never" class="dev-section"
              v-loading="devicePowerLoading || devicePowerInvLoading">
              <template #header><span>电源配置</span></template>
              <el-collapse v-model="devicePowerConfigOpen" class="dev-power-config">
                <el-collapse-item title="展开以管理节点与绑定" name="config">
                  <div class="dev-power-head" style="margin-bottom:10px">
                    <div class="dev-power-node">
                      <template v-if="devicePowerNodeId && !devicePowerNodePicking">
                        <el-tag size="small" effect="plain">节点 {{ devicePowerNodeLabel(devicePowerNodeId) }}</el-tag>
                        <el-button size="small" link type="primary" @click="startDevicePowerNodeReselect">重新选择</el-button>
                      </template>
                      <el-select
                        v-else
                        :model-value="devicePowerNodeId"
                        size="small"
                        filterable
                        clearable
                        placeholder="请先选择设备所在节点"
                        style="width:220px"
                        @change="onDevicePowerNodePick"
                      >
                        <el-option
                          v-for="n in (prNodes || [])"
                          :key="n.node_id"
                          :label="(n.display_name || n.node_id) + ' (' + n.node_id + ')'"
                          :value="n.node_id"
                        />
                      </el-select>
                    </div>
                  </div>
                  <el-alert v-if="devicePowerAlert" :title="devicePowerAlert" type="success" show-icon
                    style="margin-bottom:12px" @close="devicePowerAlert = ''" />
                  <el-alert
                    v-if="!devicePowerNodeId"
                    title="请先选择设备所在节点"
                    type="warning"
                    show-icon
                    :closable="false"
                    style="margin-bottom:12px"
                  />

                  <el-empty v-if="devicePowerFullEmpty"
                    description="该节点暂无电源通道；如需新增，请在 CtrlRes → PowerRes 手工登记或让 hub 上报">
                    <el-button type="primary" size="small" @click="goBindPowerRes">打开 PowerRes 卡片</el-button>
                  </el-empty>

                  <template v-else>
                    <div v-if="(devicePowerBindings || []).length" class="dev-power-bound">
                      <div class="cap-kind-title">已绑定到本机（{{ devicePowerEnabledBindCount }}/{{ PR_MAX_POWER_CHANNELS }}）</div>
                      <el-table :data="devicePowerBindings" border size="small">
                        <el-table-column prop="power_dev" label="电源设备" min-width="110" show-overflow-tooltip />
                        <el-table-column label="通道" width="70">
                          <template #default="{ row }">CH{{ row.channel }}</template>
                        </el-table-column>
                        <el-table-column prop="endpoint" label="端点" min-width="140" show-overflow-tooltip>
                          <template #default="{ row }"><span class="kv-mono">{{ row.endpoint || '—' }}</span></template>
                        </el-table-column>
                        <el-table-column label="位置" min-width="120" show-overflow-tooltip>
                          <template #default="{ row }">{{ prLocationText(row) }}</template>
                        </el-table-column>
                        <el-table-column label="来源" min-width="130" show-overflow-tooltip>
                          <template #default="{ row }">{{ prSourceText(row) || '—' }}</template>
                        </el-table-column>
                        <el-table-column label="槽位" width="60">
                          <template #default="{ row }">{{ row.slot != null ? row.slot : '—' }}</template>
                        </el-table-column>
                        <el-table-column prop="label" label="label" min-width="100" show-overflow-tooltip>
                          <template #default="{ row }">{{ row.label || '—' }}</template>
                        </el-table-column>
                        <el-table-column prop="note" label="备注" min-width="120" show-overflow-tooltip>
                          <template #default="{ row }">{{ row.note || '—' }}</template>
                        </el-table-column>
                        <el-table-column label="状态" width="80">
                          <template #default="{ row }">
                            <el-tag v-if="row.enabled === false" size="small" type="info">停用</el-tag>
                            <el-tag v-else size="small" type="success">启用</el-tag>
                          </template>
                        </el-table-column>
                        <el-table-column label="操作" width="140" fixed="right">
                          <template #default="{ row }">
                            <el-button size="small" type="primary" link @click="openDevicePowerNoteDialog(row)">编辑备注</el-button>
                            <el-button size="small" type="danger" link @click="doDevicePowerUnbind(row)">解绑</el-button>
                          </template>
                        </el-table-column>
                      </el-table>
                    </div>
                    <el-empty v-else-if="devicePowerNodeId" description="该设备尚未绑定电源通道" :image-size="48"
                      style="padding:8px 0 4px" />

                    <el-collapse v-if="devicePowerNodeId" v-model="devicePowerCandOpen" class="dev-power-cand">
                      <el-collapse-item title="可绑定通道" name="candidates">
                        <el-alert
                          v-if="devicePowerBindAtLimit"
                          :title="devicePowerBindLimitHint"
                          type="info"
                          show-icon
                          :closable="false"
                          style="margin-bottom:8px"
                        />
                        <div>
                          <el-table v-if="(devicePowerCandidates || []).length" :data="devicePowerCandidates" border size="small">
                            <el-table-column prop="power_dev" label="电源设备" min-width="110" show-overflow-tooltip>
                              <template #default="{ row }">{{ row.name || row.power_dev }}</template>
                            </el-table-column>
                            <el-table-column label="通道" width="70">
                              <template #default="{ row }">CH{{ row.channel }}</template>
                            </el-table-column>
                            <el-table-column label="端点" min-width="140" show-overflow-tooltip>
                              <template #default="{ row }"><span class="kv-mono">{{ row.endpoint || '—' }}</span></template>
                            </el-table-column>
                            <el-table-column label="位置" min-width="120" show-overflow-tooltip>
                              <template #default="{ row }">{{ prLocationText(row) }}</template>
                            </el-table-column>
                            <el-table-column label="来源" min-width="130" show-overflow-tooltip>
                              <template #default="{ row }">{{ prSourceText(row) || '—' }}</template>
                            </el-table-column>
                            <el-table-column label="当前状态" width="90">
                              <template #default="{ row }">{{ row.state || '—' }}</template>
                            </el-table-column>
                            <el-table-column label="绑定情况" min-width="140">
                              <template #default="{ row }">
                                <el-tag v-if="prBoundDeviceId(row)" size="small" type="warning">
                                  已绑 {{ prDeviceName(prBoundDeviceId(row)) || prBoundDeviceId(row) }}
                                </el-tag>
                                <span v-else class="comres-muted">未绑定</span>
                              </template>
                            </el-table-column>
                            <el-table-column label="操作" width="100" fixed="right">
                              <template #default="{ row }">
                                <el-tooltip
                                  v-if="devicePowerBindAtLimit"
                                  :content="devicePowerBindLimitHint"
                                  placement="top"
                                >
                                  <span>
                                    <el-button size="small" type="primary" disabled>绑定</el-button>
                                  </span>
                                </el-tooltip>
                                <el-tooltip
                                  v-else-if="!(row.endpoint && String(row.endpoint).trim())"
                                  content="该通道端点缺失，请在 PowerRes 卡片补登记"
                                  placement="top"
                                >
                                  <span>
                                    <el-button size="small" type="primary" disabled>绑定</el-button>
                                  </span>
                                </el-tooltip>
                                <el-button
                                  v-else
                                  size="small"
                                  type="primary"
                                  :loading="devicePowerBindBusy === devicePowerCandRowKey(row)"
                                  :disabled="!!devicePowerBindBusy || !devicePowerNodeId"
                                  @click="doDevicePowerBind(row)"
                                >绑定</el-button>
                              </template>
                            </el-table-column>
                          </el-table>
                          <p v-else class="comres-muted" style="font-size:12px;margin:4px 0">
                            该节点暂无可绑定通道（均已绑本机，或尚无登记）。
                          </p>
                        </div>
                      </el-collapse-item>
                    </el-collapse>
                  </template>
                </el-collapse-item>
              </el-collapse>
            </el-card>
          </el-col>

          <el-col :xs="24" :sm="24" :md="8">
            <el-card shadow="never" class="dev-section">
              <template #header><span>健康摘要</span></template>
              <el-descriptions :column="1" border size="small">
                <el-descriptions-item label="健康级别">{{ devicePage.health_level || '—' }}</el-descriptions-item>
                <el-descriptions-item label="状态">
                  <el-tag size="small" :type="statusTag[devicePage.status] || 'info'">{{ devicePage.status }}</el-tag>
                </el-descriptions-item>
                <el-descriptions-item label="最近探测">{{ devicePage.last_probe_at ? formatLocal(devicePage.last_probe_at) : '从未探测' }}</el-descriptions-item>
                <el-descriptions-item v-if="devicePage.last_probe_error" label="上次探测失败原因">
                  <span style="color:#f56c6c">{{ devicePage.last_probe_error }}</span>
                </el-descriptions-item>
                <el-descriptions-item label="最近在线">{{ devicePage.last_seen_at ? formatLocal(devicePage.last_seen_at) : '—' }}</el-descriptions-item>
                <el-descriptions-item label="串口可用">{{ devicePage.serial_openable ? '是' : '否' }}（{{ devicePage.serial_ports || 0 }}）</el-descriptions-item>
                <el-descriptions-item v-if="devicePage.status_reason && devicePage.status_reason !== 'ok'" label="状态原因">{{ deviceReasonText(devicePage.status_reason) }}</el-descriptions-item>
                <el-descriptions-item v-if="devicePage.status_reason === 'ok' && devicePage.serial_status_reason && devicePage.serial_status_reason !== 'ok'" label="串口状态">{{ deviceReasonText(devicePage.serial_status_reason) }}</el-descriptions-item>
                <el-descriptions-item label="电源绑定">{{ (devicePowerBindings || []).length }} 路</el-descriptions-item>
              </el-descriptions>
            </el-card>
            <DeviceLeaseHistory :key="devicePage.device_id" :device="devicePage"
              :api="api" :format-local="formatLocal" :admin="me.role === 'admin'" />
          </el-col>
        </el-row>
        <el-dialog
          v-model="devicePowerNoteDlg.visible"
          title="编辑电源备注"
          width="440px"
          append-to-body
          :close-on-click-modal="!devicePowerNoteDlg.saving"
          :close-on-press-escape="!devicePowerNoteDlg.saving"
        >
          <p class="comres-muted" style="margin:0 0 8px;font-size:12px">
            {{ devicePowerNoteDlg.power_dev }} CH{{ devicePowerNoteDlg.channel }}
          </p>
          <el-input
            v-model="devicePowerNoteDlg.note"
            type="textarea"
            :rows="3"
            maxlength="255"
            show-word-limit
            placeholder="可写上下电、strap、有效电平等说明；留空保存即清空"
            :disabled="devicePowerNoteDlg.saving"
          />
          <template #footer>
            <el-button :disabled="devicePowerNoteDlg.saving" @click="devicePowerNoteDlg.visible = false">取消</el-button>
            <el-button type="primary" :loading="devicePowerNoteDlg.saving" @click="saveDevicePowerNote">保存</el-button>
          </template>
        </el-dialog>
      </div>

      <!-- 资源调度：占用 / 排队 / 异常 -->
      <div v-else-if="active === 'scheduling'">
        <h2>资源调度</h2>
        <el-tabs v-model="schedulingTab">
          <el-tab-pane label="占用" name="leases">
        <el-table :data="leases" border size="small">
          <el-table-column label="租约" width="120">
            <template #default="{ row }">
              <EntityId :id="row.lease_id" kind="lease" />
            </template>
          </el-table-column>
          <el-table-column label="设备" min-width="280">
            <template #default="{ row }">
              <div class="sched-dev">
                <div class="sched-dev-r1">
                  <span :class="healthDotClass(row.health_level) || 'sched-health-dot'" :title="row.health_level"></span>
                  <EntityId v-if="row.device_id" :id="row.device_id" kind="device" link
                    @open="row.virtual ? showDebugLease(row) : enterDevicePage(row.device_id)" />
                  <EntityId v-else id="" kind="device" />
                  <EntityName :name="row.display_name" :device-id="row.device_id" :virtual="!!row.virtual" />
                  <span v-if="row.device_ip" class="sched-dev-ip">· {{ row.device_ip }}</span>
                </div>
                <div class="sched-dev-r3">
                  <el-tag v-if="row.virtual" size="small" class="sched-dev-chip">虚拟设备</el-tag>
                  <el-tooltip v-if="leaseComSummary(row)" :content="leaseComSummary(row).tip" placement="top">
                    <el-tag size="small" effect="plain" class="sched-dev-chip">{{ leaseComSummary(row).label }}</el-tag>
                  </el-tooltip>
                  <el-tooltip v-if="leasePwrSummary(row)" :content="leasePwrSummary(row).tip" placement="top">
                    <el-tag size="small" effect="plain" type="warning" class="sched-dev-chip">{{ leasePwrSummary(row).label }}</el-tag>
                  </el-tooltip>
                  <template v-if="leaseCapTags(row).length">
                    <el-tag
                      v-for="t in leaseCapTags(row).slice(0, 3)"
                      :key="t.key"
                      size="small"
                      type="info"
                      effect="plain"
                      class="sched-dev-chip"
                    >{{ t.label }}</el-tag>
                    <el-tooltip
                      v-if="leaseCapTags(row).length > 3"
                      :content="leaseCapTags(row).map(x => x.label).join(' · ')"
                      placement="top"
                    >
                      <el-tag size="small" type="info" effect="plain" class="sched-dev-chip">+{{ leaseCapTags(row).length - 3 }}</el-tag>
                    </el-tooltip>
                  </template>
                </div>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="申请人" width="170">
            <template #default="{ row }">
              <template v-if="leaseApplicantMode(row).mode === 'both'">
                <el-tooltip :content="String(row.name || '').trim()" placement="top">
                  <div class="sched-applicant-name">{{ String(row.name || '').trim() }}</div>
                </el-tooltip>
                <el-tooltip :content="String(row.email || '').trim()" placement="top">
                  <div class="sched-applicant-email">{{ String(row.email || '').trim() }}</div>
                </el-tooltip>
              </template>
              <el-tooltip
                v-else-if="leaseApplicantMode(row).mode === 'name'"
                :content="String(row.name || '').trim()"
                placement="top"
              >
                <div class="sched-applicant-name">{{ String(row.name || '').trim() }}</div>
              </el-tooltip>
              <el-tooltip
                v-else
                :content="String(row.email || '').trim() || '-'"
                placement="top"
                :disabled="!String(row.email || '').trim()"
              >
                <div class="sched-applicant-email">{{ String(row.email || '').trim() || '-' }}</div>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column label="用途" min-width="240">
            <template #default="{ row }">
              <el-tooltip v-if="row.purpose" :content="row.purpose" placement="top">
                <div class="sched-purpose">{{ row.purpose }}</div>
              </el-tooltip>
              <span v-else>-</span>
            </template>
          </el-table-column>
          <el-table-column label="Agent" width="120">
            <template #default="{ row }">
              <el-tooltip :content="row.agent_label || '-'" placement="top" :disabled="!row.agent_label">
                <span class="sched-ellipsis">{{ row.agent_label || '-' }}</span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column label="来源" width="68">
            <template #default="{ row }">{{ leaseOriginLabel(row.origin) }}</template>
          </el-table-column>
          <el-table-column label="到期" width="116">
            <template #default="{ row }">
              <el-tooltip :content="leaseExpireTip(row.expires_at)" placement="top">
                <span>{{ leaseExpireShort(row.expires_at) }}</span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="84">
            <template #default="{ row }">
              <el-tag size="small" :type="leaseStateTagType(row.state)">{{ row.state }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="190" fixed="right">
            <template #default="{ row }">
              <div v-if="row.virtual" class="sched-lease-ops">
                <el-button size="small" type="primary" link @click="showDebugLease(row)">查看设备</el-button>
                <el-button
                  v-if="me?.role === 'admin'"
                  size="small"
                  :type="row.state === 'RESERVED' ? 'warning' : 'danger'"
                  @click="forceReleaseLease(row)"
                >{{ debugLeaseActionLabel(row) }}</el-button>
                <el-tooltip v-else-if="row.state === 'RESERVED'" content="仅管理员可释放预留" placement="top">
                  <el-button size="small" disabled>释放预留</el-button>
                </el-tooltip>
              </div>
              <div v-else class="sched-lease-ops">
                <template v-if="isMyLeaseRow(row)">
                  <el-tooltip :content="leaseMaxTip() + ' · 到期 ' + formatLocal(row.expires_at)" placement="top">
                    <el-button size="small" type="primary" link :loading="leaseRenewBusy" @click="renewLeaseById(row.lease_id)">续租</el-button>
                  </el-tooltip>
                  <el-button size="small" type="primary" link @click="releaseLeaseById(row.lease_id)">释放</el-button>
                </template>
                <el-button
                  v-if="me && me.role === 'admin'"
                  size="small"
                  type="danger"
                  @click="forceReleaseLease(row)"
                >强制回收</el-button>
                <el-tooltip v-else-if="me && me.role !== 'admin'" content="仅管理员可强制回收" placement="top">
                  <el-button size="small" disabled>强制回收</el-button>
                </el-tooltip>
              </div>
            </template>
          </el-table-column>
        </el-table>
          </el-tab-pane>

          <el-tab-pane label="排队" name="queue">
        <h3>按机型组</h3>
        <el-table :data="queueData ? queueData.by_model : []" border>
          <el-table-column prop="target_code" label="机型" />
          <el-table-column prop="queued" label="排队数" />
          <el-table-column prop="offered" label="已发 offer" />
          <el-table-column label="等待者"><template #default="{ row }">{{ row.waiters.length }}</template></el-table-column>
        </el-table>
        <h3>按设备</h3>
        <el-table :data="queueData ? queueData.by_device : []" border>
          <el-table-column prop="target_code" label="设备" />
          <el-table-column prop="queued" label="排队数" />
          <el-table-column prop="offered" label="已发 offer" />
          <el-table-column label="等待者"><template #default="{ row }">{{ row.waiters.length }}</template></el-table-column>
        </el-table>
        <h3>全部条目（点行首 + 展开看「是谁 / 等哪台机型 / 等多久」）</h3>
        <el-table :data="queueData ? queueData.entries : []" border>
          <el-table-column type="expand">
            <template #default="{ row }">
              <div style="padding: 8px 24px; line-height: 1.9">
                <div><b>申请人：</b>{{ row.name || '-' }} &lt;{{ row.email || '-' }}&gt;</div>
                <div><b>agent_label：</b>{{ row.agent_label || '-' }}</div>
                <div><b>等待机型：</b>{{ row.model || '-' }}（{{ row.target_type === 'product' ? '按机型池' : '指定设备 ' + row.target_code }}）</div>
                <div><b>已等待：</b>{{ row.waited_text }}</div>
                <div><b>用途：</b>{{ row.purpose || '-' }}</div>
              </div>
            </template>
          </el-table-column>
          <el-table-column prop="entry_id" label="ticket" width="140" />
          <el-table-column prop="target_code" label="目标" width="150" />
          <el-table-column prop="target_type" label="类型" width="90" />
          <el-table-column prop="email" label="申请者" width="180" />
          <el-table-column prop="priority" label="priority" width="90" />
          <el-table-column prop="position" label="队位" width="70" />
          <el-table-column prop="state" label="状态" width="110" />
          <el-table-column label="已等待" width="130"><template #default="{ row }">{{ row.waited_text }}</template></el-table-column>
          <el-table-column label="offer 倒计时" width="130"><template #default="{ row }">{{ offerCountdown(row) }}</template></el-table-column>
          <el-table-column label="入队时间" width="200"><template #default="{ row }">{{ formatLocal(row.joined_at) }}</template></el-table-column>
        </el-table>
          </el-tab-pane>

          <el-tab-pane :label="releasingDevices.length ? '异常/待修复 · 释放中 ' + releasingDevices.length : '异常/待修复'" name="anomaly">
        <template v-if="releasingDevices.length">
          <h3>虚拟设备等待端侧确认释放</h3>
          <p>系统自动重试，确认释放或保护到期前不能再次分配。长时间未确认时，请检查节点版本、共享状态和 TRES 授权。</p>
          <el-table :data="releasingDevices" border>
            <el-table-column label="设备" min-width="220">
              <template #default="{ row }"><EntityName :name="row.display_name" :device-id="row.device_id" :virtual="!!row.device_id && String(row.device_id).startsWith('DBG-')" /></template>
            </el-table-column>
            <el-table-column label="设备 ID" min-width="210">
              <template #default="{ row }"><EntityId :id="row.device_id" kind="device" /></template>
            </el-table-column>
            <el-table-column label="原租约" min-width="200">
              <template #default="{ row }"><EntityId :id="row.lease_id" kind="lease" /></template>
            </el-table-column>
            <el-table-column label="开始释放" width="170"><template #default="{ row }">{{ row.release_since ? formatLocal(row.release_since) : '—' }}</template></el-table-column>
            <el-table-column label="保护到期" width="170"><template #default="{ row }">{{ formatLocal(row.expires_at) }}</template></el-table-column>
            <el-table-column v-if="me?.role === 'admin'" label="操作" width="120">
              <template #default="{ row }">
                <el-button v-if="me?.role === 'admin'" size="small" @click="forceReleaseLease(row, true)">重试释放</el-button>
                <el-tooltip v-else content="仅管理员可重试释放" placement="top">
                  <el-button size="small" disabled>重试释放</el-button>
                </el-tooltip>
              </template>
            </el-table-column>
          </el-table>
        </template>
        <h3>offline 设备（连续失败轮次）</h3>
        <el-table :data="anomalies ? anomalies.offline : []" border>
          <el-table-column label="ID" width="140"><template #default="{ row }"><EntityId :id="row.device_id" kind="device" /></template></el-table-column>
          <el-table-column label="名称"><template #default="{ row }"><EntityName :name="row.display_name" :device-id="row.device_id" /></template></el-table-column>
          <el-table-column prop="model_class" label="机型" width="130" />
          <el-table-column prop="owner" label="责任人" width="150" />
          <el-table-column prop="position_code" label="位置" width="130" />
          <el-table-column prop="health_level" label="健康" width="80" />
          <el-table-column prop="consecutive_failures" label="连续失败" width="90" />
          <el-table-column label="最后在线" width="200"><template #default="{ row }">{{ formatLocal(row.last_seen_at) }}</template></el-table-column>
        </el-table>
        <h3>suspect（降级未掉线）</h3>
        <el-table :data="anomalies ? anomalies.suspect : []" border>
          <el-table-column label="ID" width="140"><template #default="{ row }"><EntityId :id="row.device_id" kind="device" /></template></el-table-column>
          <el-table-column label="名称"><template #default="{ row }"><EntityName :name="row.display_name" :device-id="row.device_id" /></template></el-table-column>
          <el-table-column prop="owner" label="责任人" width="150" />
          <el-table-column prop="position_code" label="位置" width="130" />
          <el-table-column prop="health_level" label="健康" width="80" />
          <el-table-column prop="consecutive_failures" label="连续失败" width="90" />
        </el-table>
        <h3>待清理（pending 超 {{ anomalies ? anomalies.pending_cleanup_days : 30 }} 天）</h3>
        <el-table :data="anomalies ? anomalies.cleanup : []" border>
          <el-table-column label="ID" width="140"><template #default="{ row }"><EntityId :id="row.device_id" kind="device" /></template></el-table-column>
          <el-table-column label="名称"><template #default="{ row }"><EntityName :name="row.display_name" :device-id="row.device_id" /></template></el-table-column>
          <el-table-column prop="owner" label="责任人" width="150" />
          <el-table-column prop="position_code" label="位置" width="130" />
          <el-table-column prop="days_pending" label="pending 天数" width="120" />
          <el-table-column label="登记时间" width="200"><template #default="{ row }">{{ formatLocal(row.created_at) }}</template></el-table-column>
        </el-table>
        <h3>通知流水</h3>
        <el-table :data="notices" border>
          <el-table-column label="时间" width="200"><template #default="{ row }">{{ formatLocal(row.created_at) }}</template></el-table-column>
          <el-table-column prop="event_type" label="类型" width="160" />
          <el-table-column prop="title" label="标题" />
          <el-table-column prop="severity" label="级别" width="90" />
        </el-table>
        <h3>最近巡检</h3>
        <el-table :data="patrolRuns" border>
          <el-table-column label="时间" width="200"><template #default="{ row }">{{ formatLocal(row.ended_at) }}</template></el-table-column>
          <el-table-column label="模式" width="90">
            <template #default="{ row }">{{ row.mode === 'recover' ? '快轮询' : '全量' }}</template>
          </el-table-column>
          <el-table-column prop="scanned_count" label="扫描" width="90" />
          <el-table-column prop="l3_count" label="L3" width="80" />
          <el-table-column prop="suspect_count" label="suspect" width="100" />
          <el-table-column prop="offline_count" label="offline" width="100" />
        </el-table>
          </el-tab-pane>
        </el-tabs>
      </div>

      <!-- 接入申请（发接入凭据，管理员） -->
      <div v-else-if="active === 'onboarding' && !me.temporary">
        <h2>接入申请</h2>
        <p style="color:#909399">为新接入方发放 rr_ 凭据：先预览，再决定是否发邮件；邮件正文含 MCP 配置与接入说明。</p>
        <el-form label-width="100px" style="max-width: 640px">
          <el-form-item label="从通讯录选">
            <el-select v-model="sendForm.emails" multiple filterable placeholder="可多选" style="width: 100%">
              <el-option v-for="c in contacts" :key="c.email" :label="(c.name || c.email) + ' <' + c.email + '>'" :value="c.email" />
            </el-select>
          </el-form-item>
          <el-form-item label="或手填邮箱">
            <el-input v-model="sendForm.manual_emails" type="textarea" :rows="2" placeholder="多个邮箱用逗号 / 换行分隔" />
          </el-form-item>
          <el-form-item label="仅姓名（不发邮件）">
            <div style="width: 100%">
              <div style="display: flex; gap: 8px; margin-bottom: 8px">
                <el-input v-model="holderDraft.name" placeholder="姓名" style="width: 160px" />
                <el-input v-model="holderDraft.note" placeholder="备注（可选）" style="flex: 1" />
                <el-button @click="addManualHolder">添加</el-button>
              </div>
              <el-tag
                v-for="(h, idx) in sendForm.manual_holders"
                :key="idx"
                closable
                style="margin: 0 6px 6px 0"
                @close="removeManualHolder(idx)"
              >{{ h.name }}{{ h.note ? '（' + h.note + '）' : '' }}</el-tag>
              <div v-if="!sendForm.manual_holders.length" style="color: #909399; font-size: 12px">可添加无邮箱条目：只生成 token，确认发送时跳过发信</div>
            </div>
          </el-form-item>
          <el-form-item label="权限">
            <el-select v-model="sendForm.role" style="width: 160px">
              <el-option label="user（普通）" value="user" />
              <el-option label="admin（管理员）" value="admin" />
            </el-select>
          </el-form-item>
          <el-form-item label="备注"><el-input v-model="sendForm.note" placeholder="可选，写入凭据备注与邮件" /></el-form-item>
          <el-form-item label="有效期">
            <el-input-number v-model="sendForm.valid_days" :min="1" :max="3650" /> <span style="margin-left: 8px">天</span>
          </el-form-item>
          <el-form-item><el-button type="primary" :loading="generating" @click="generateCredentials">生成凭据（预览）</el-button></el-form-item>
        </el-form>
        <el-table v-if="sendResults.length" :data="sendResults" border style="margin-top: 12px">
          <el-table-column prop="email" label="邮箱" width="240" />
          <el-table-column prop="role" label="权限" width="80" />
          <el-table-column label="token" width="220"><template #default="{ row }"><span class="mono">{{ row.token }}</span></template></el-table-column>
          <el-table-column label="发送结果" width="100"><template #default="{ row }"><el-tag :type="row.sent ? 'success' : 'danger'">{{ row.sent ? '成功' : '失败' }}</el-tag></template></el-table-column>
          <el-table-column prop="error" label="错误" />
        </el-table>
      </div>

      <!-- 凭据台账 -->
      <div v-else-if="active === 'credentials' && !me.temporary">
        <h2>凭据</h2>
        <el-tabs v-model="credentialTab">
          <el-tab-pane label="有效凭据" name="active">
            <el-table :data="credentials.filter((c) => !c.revoked)" border>
              <el-table-column prop="email" label="邮箱" width="200" />
              <el-table-column label="姓名" width="155">
                <template #default="{ row }">
                  <span>{{ row.name || '未填写' }}</span>
                  <el-button v-if="me.role === 'admin' || row.email === me.email" link type="primary"
                    size="small" @click="editAccountName(row)">编辑姓名</el-button>
                </template>
              </el-table-column>
              <el-table-column label="权限" width="100">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.role === 'admin' ? 'danger' : 'info'" effect="plain">{{ row.role }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="token_prefix" label="token 前缀" width="140" />
              <el-table-column prop="agent_label" label="Agent" width="140" />
              <el-table-column prop="note" label="备注" width="140" />
              <el-table-column label="到期时间" width="200"><template #default="{ row }">{{ formatLocal(row.expires_at) }}</template></el-table-column>
              <el-table-column label="创建时间" width="200"><template #default="{ row }">{{ formatLocal(row.created_at) }}</template></el-table-column>
              <el-table-column label="操作" width="260" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" @click="renewCredential(row.id)">续期</el-button>
                  <el-button size="small" type="danger" @click="revokeCredential(row.id)">吊销</el-button>
                  <el-button
                    v-if="me && me.role === 'admin' && row.role === 'user'"
                    size="small" type="primary" plain
                    @click="setCredentialRole(row, 'admin')"
                  >设为管理员</el-button>
                  <el-button
                    v-if="me && me.role === 'admin' && row.role === 'admin' && !isSelfCredentialRow(row)"
                    size="small" type="warning" plain
                    @click="setCredentialRole(row, 'user')"
                  >设为普通用户</el-button>
                </template>
              </el-table-column>
            </el-table>
          </el-tab-pane>
          <el-tab-pane :label="'已吊销 (' + credentials.filter((c) => c.revoked).length + ')'" name="revoked">
            <el-table :data="credentials.filter((c) => c.revoked)" border>
              <el-table-column prop="email" label="邮箱" width="200" />
              <el-table-column prop="name" label="姓名" width="120" />
              <el-table-column prop="role" label="权限" width="80" />
              <el-table-column prop="token_prefix" label="token 前缀" width="140" />
              <el-table-column prop="agent_label" label="Agent" width="140" />
              <el-table-column prop="note" label="备注" width="140" />
              <el-table-column label="到期时间" width="200"><template #default="{ row }">{{ formatLocal(row.expires_at) }}</template></el-table-column>
              <el-table-column label="操作" width="300" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" type="warning" @click="restoreCredential(row.id)">恢复</el-button>
                  <el-button size="small" type="danger" @click="deleteCredential(row.id)">删除</el-button>
                  <el-button size="small" type="danger" plain @click="forceDeleteCredential(row.id)">强制删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </el-tab-pane>
        </el-tabs>
      </div>

      <!-- CtrlRes：一页两卡片（el-tabs）。选 tabs 而非并列 el-card：与 ?card= 深链一一对应，且 COMRes 内部已有多层 el-card，避免再套一层。 -->
      <div v-else-if="active === 'ctrlres'">
        <el-tabs v-model="ctrlresCard" @tab-change="onCtrlresCardChange">
          <el-tab-pane label="COMRes" name="comres">
        <!-- 串口恢复对话框（readonly / restart_adbd / reboot） -->
        <el-dialog v-model="recoverDialog" title="串口恢复" width="720px" append-to-body>
          <div v-if="recoverDevice">
            <p style="margin:0 0 8px">
              设备 <strong>{{ recoverDevice.identity.display_name || recoverDevice.device_id }}</strong>
              · {{ recoverChannel && recoverChannel.com }}
              · {{ recoverChannel && recoverChannel.endpoint }}
            </p>
            <el-radio-group v-model="recoverLevel">
              <el-radio-button label="readonly">只读排障</el-radio-button>
              <el-radio-button label="restart_adbd">重启 adbd</el-radio-button>
              <el-radio-button label="reboot">整机重启</el-radio-button>
            </el-radio-group>
            <el-alert v-if="recoverLevel !== 'readonly'" type="warning" :closable="false" show-icon
                      style="margin-top:10px"
                      :title="recoverLevel === 'reboot'
                        ? '会整机重启，ADB 与串口会短暂断开，属正常现象'
                        : '会重启 adbd，ADB 连接短暂中断后自动恢复'" />
            <div v-if="recoverResult">
              <p style="margin:12px 0 6px">
                <el-tag size="small" :type="recoverResult.ok ? 'success' : 'danger'">
                  {{ recoverResult.ok ? '完成' : '未确认完成' }}
                </el-tag>
                <span class="comres-muted" style="font-size:12px;margin-left:8px">
                  {{ recoverResult.level_label }} · {{ recoverResult.duration_ms }}ms
                </span>
              </p>
              <pre class="recover-out">{{ recoverResult.output || '（无输出）' }}</pre>
            </div>
          </div>
          <template #footer>
            <el-button @click="recoverDialog = false">关闭</el-button>
            <el-button type="danger" :loading="recoverBusy" @click="runRecover">执行</el-button>
          </template>
        </el-dialog>

        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:12px;flex-wrap:wrap">
          <h2 style="margin:0">COMRes</h2>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <el-tag
              size="small"
              :type="comresAuthPendingCount > 0 ? 'warning' : 'info'"
              style="cursor:pointer"
              @click="openComresAuthDrawer"
            >待审批 {{ comresAuthPendingCount }} 条</el-tag>
            <span v-if="comresAuthLastApprovedAt" class="comres-muted" style="font-size:12px">
              上次批准 {{ formatLocal(comresAuthLastApprovedAt) }}
            </span>
            <el-button size="small" type="primary" plain @click="openComresAuthDrawer">授权</el-button>
          </div>
        </div>

        <div class="comres-subtabs" role="tablist">
          <button
            v-for="t in COMRES_TABS"
            :key="t.key"
            type="button"
            role="tab"
            class="comres-subtab"
            :class="{ 'is-active': comresTab === t.key }"
            :aria-selected="comresTab === t.key"
            @click="switchComresTab(t.key)"
          >{{ t.label }}</button>
        </div>

        <el-alert v-if="comresTab === 'nodes' && wlNodesError" type="error" :closable="false" show-icon
                  :title="'节点列表：' + wlNodesError" style="margin-bottom:10px" />
        <el-alert v-if="comresTab === 'pool' && comresError" type="error" :closable="false" show-icon
                  :title="'资源池：' + comresError" style="margin-bottom:10px" />
        <el-alert v-if="comresTab === 'nodes' && wlDetailError" type="error" :closable="false" show-icon
                  :title="'节点详情：' + wlDetailError" style="margin-bottom:10px" />

        <!-- 节点视图 -->
        <template v-if="comresTab === 'nodes'">
        <el-card v-if="!wlDetail" style="margin-bottom:16px" shadow="never" class="comres-panel">
          <template #header>
            <div style="display:flex;justify-content:space-between;align-items:center">
              <span>节点视图（/api/wirelog/nodes）</span>
              <el-button size="small" @click="loadWlNodes">刷新</el-button>
            </div>
          </template>
          <el-table :data="wlNodes" stripe
                    :row-class-name="wlNodeRowClass">
            <el-table-column prop="node_id" label="node_id" min-width="180" />
            <el-table-column prop="display_name" label="名称" min-width="140">
              <template #default="{ row }">
                <el-link type="primary" :underline="false"
                         @click.stop="openWlDetail(row.node_id)">
                  {{ row.display_name }}
                </el-link>
              </template>
            </el-table-column>
            <el-table-column prop="ip" label="IP" min-width="130" />
            <el-table-column label="授权" width="140">
              <template #default="{ row }">
                <el-tooltip
                  :content="wlAuthSourceLabel(wlNodeAuthSource(row)) || '无来源'"
                  :disabled="!wlAuthSourceLabel(wlNodeAuthSource(row))"
                  placement="top"
                >
                  <div>
                    <el-tag size="small" :type="wlAuthBadge(wlNodeAuthStatus(row)).type">
                      {{ wlAuthBadge(wlNodeAuthStatus(row)).label }}
                    </el-tag>
                    <div v-if="wlAuthSourceLabel(wlNodeAuthSource(row))"
                         class="comres-muted" style="font-size:11px;margin-top:2px">
                      {{ wlAuthSourceLabel(wlNodeAuthSource(row)) }}
                    </div>
                  </div>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="100">
              <template #default="{ row }">
                <el-tag size="small" :type="wlStatusType(row.status)">{{ row.status }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="在线端口数" width="110">
              <template #default="{ row }">{{ wlOnlinePortCount(row.node_id) }}</template>
            </el-table-column>
            <el-table-column label="" width="24" class-name="wl-spacer-col" />
            <el-table-column label="串口资源" min-width="160">
              <template #default="{ row }">
                <template v-if="!wlNodeAuthorized(row)">
                  <span class="comres-muted">未授权，点右上角授权</span>
                </template>
                <template v-else-if="!wlNodeHasSerial(row.node_id)">
                  <span class="comres-muted">无串口资源</span>
                </template>
                <span v-else>{{ wlNodeSerialRows(row.node_id).length }} 路</span>
              </template>
            </el-table-column>
            <el-table-column prop="model_class" label="机型" width="110" />
            <el-table-column label="客户端版本" width="170">
              <template #default="{ row }">
                <el-tag v-if="row.version_too_old" type="danger" size="small" style="margin-right:6px">待升级</el-tag>
                <span>{{ wlClientVersion(row) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="位置" width="140" show-overflow-tooltip>
              <template #default="{ row }">
                <el-tooltip :content="wlNodeRegisteredLocation(row)"
                            placement="top"
                            :disabled="!wlNodeRegisteredLocation(row)">
                  <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:inline-block;max-width:100%">
                    {{ wlNodeRegisteredLocationText(row) }}
                  </span>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="接入地址" width="220">
              <template #default="{ row }">
                <el-tooltip :content="wlNodeConsoleUrlEffective(row) || wlNodeAccessText(row)"
                            placement="top" :disabled="!wlNodeAccessHost(row)">
                  <span style="display:inline-flex;align-items:center;gap:6px;max-width:100%">
                    <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
                      {{ wlNodeAccessText(row) }}
                    </span>
                    <a v-if="wlNodeConsoleUrlEffective(row)" href="javascript:;"
                       class="wl-com-link" style="flex-shrink:0"
                       @click.stop="openWlNodeConsole(row)">控制台 ↗</a>
                  </span>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="最近心跳" min-width="220">
              <template #default="{ row }">
                <span :style="wlHeartbeatTimedOut(row) ? 'color:var(--el-color-danger)' : ''">
                  {{ formatLocal(row.last_heartbeat_at) }}
                  <span v-if="row.last_heartbeat_at" class="comres-muted">（{{ formatHeartbeatAge(row) }}）</span>
                </span>
                <el-tag v-if="wlHeartbeatTimedOut(row)" size="small" type="danger" style="margin-left:6px">超时</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="详情" width="70" fixed="right">
              <template #default="{ row }">
                <el-button size="small" link type="primary"
                           @click.stop="openWlDetail(row.node_id)">详情</el-button>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="210" fixed="right">
              <template #default="{ row }">
                <el-button v-if="row.status !== 'retired' && me.role === 'admin'" size="small"
                           type="warning" plain
                           @click.stop="wlPurge(row)">退役并删除</el-button>
                <el-button v-if="row.status !== 'retired' && me.role !== 'admin'" size="small"
                           type="warning" plain
                           @click.stop="wlRetire(row)">退役</el-button>
                <el-button v-if="row.status === 'retired' && me.role === 'admin'" size="small"
                           type="danger"
                           @click.stop="wlDelete(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
          <p class="comres-muted" style="font-size:12px;margin:12px 0 0">
            新节点请由客户端自助申请（deskserialhub）；token 在节点详情中查看/复制。
          </p>
        </el-card>

        <!-- 0.54.30：详情模式下外层为透明点击垫层，点空白（垫层自身）或 Esc 返回列表 -->
        <div v-else class="wl-detail-backdrop" style="padding:10px 4px"
             @click.self="closeWlDetail">
        <el-card style="margin-bottom:16px" shadow="never" class="comres-panel">
          <template #header>
            <div style="display:flex;justify-content:space-between;align-items:center">
              <span>节点详情：{{ wlDetail.node_id }}</span>
              <el-button size="small" @click="closeWlDetail">返回列表</el-button>
            </div>
          </template>

          <el-descriptions :column="3" border size="small">
            <el-descriptions-item label="名称">{{ wlDetail.display_name }}</el-descriptions-item>
            <el-descriptions-item label="状态">
              <el-tag size="small" :type="wlStatusType(wlDetail.status)">{{ wlDetail.status }}</el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="IP">{{ wlDetail.ip }}</el-descriptions-item>
            <el-descriptions-item label="客户端版本">{{ wlClientVersion(wlDetail) }}</el-descriptions-item>
            <el-descriptions-item v-if="!me.temporary" label="node_token">
              <span class="comres-muted">{{ wlDetail.node_token_masked || (wlDetail.token_prefix ? wlDetail.token_prefix + '…' : '—') }}</span>
              <el-button size="small" link type="primary" style="margin-left:8px"
                         :disabled="!wlDetail.node_token"
                         @click="copyNodeToken">复制</el-button>
            </el-descriptions-item>
            <el-descriptions-item label="最近心跳">
              <span :style="wlHeartbeatTimedOut(wlDetail) ? 'color:var(--el-color-danger)' : ''">
                {{ wlDetail.last_heartbeat_at ? formatLocal(wlDetail.last_heartbeat_at) : '—' }}
                <span v-if="wlDetail.last_heartbeat_at" class="comres-muted">（{{ formatHeartbeatAge(wlDetail) }}）</span>
              </span>
              <el-tag v-if="wlHeartbeatTimedOut(wlDetail)" size="small" type="danger" style="margin-left:6px">超时</el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="心跳间隔">
              {{ wlDetail.heartbeat_interval_s != null ? wlDetail.heartbeat_interval_s + ' 秒' : '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="心跳年龄">{{ formatHeartbeatAge(wlDetail) }}</el-descriptions-item>
            <el-descriptions-item label="在线端口数">{{ wlOnlinePortCount(wlDetail.node_id) }}</el-descriptions-item>
          </el-descriptions>
          <el-alert type="info" :closable="false" show-icon style="margin:12px 0 0"
                    v-if="!me.temporary" title="节点凭据由客户端自助申请签发；详情可复制 node_token。宿主自行 register/heartbeat。" />
        </el-card>

        <el-card style="margin-bottom:16px" shadow="never" class="comres-panel">
          <template #header><span>位置与接入</span></template>
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="登记位置">
              <template v-if="wlNodeRegisteredLocation(wlDetail)">
                {{ wlNodeRegisteredLocation(wlDetail) }}
              </template>
              <span v-else class="comres-muted">未登记（需 deskserialhub 0.4.61+）</span>
            </el-descriptions-item>
            <el-descriptions-item label="接入地址">
              <template v-if="wlNodeAccessHost(wlDetail)">
                {{ wlNodeAccessText(wlDetail) }}
              </template>
              <span v-else class="comres-muted">—</span>
            </el-descriptions-item>
            <el-descriptions-item label="机器名">
              {{ wlDetailLocVal('machine_name') || wlDetail.display_name || '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="内网 IP">
              {{ wlDetailLocVal('ip') || wlDetail.ip || '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="对外开放地址">
              <template v-if="wlDetailLocVal('advertise_host')">
                {{ wlDetailLocVal('advertise_host') }}
              </template>
              <span v-else class="comres-muted">客户端未上报</span>
            </el-descriptions-item>
            <el-descriptions-item label="控制台地址">
              <template v-if="wlNodeConsoleUrlEffective(wlDetail)">
                <a class="wl-com-link" :href="wlNodeConsoleUrlEffective(wlDetail)"
                   target="_blank" rel="noopener">{{ wlNodeConsoleUrlEffective(wlDetail) }}</a>
                <el-button size="small" link type="primary" style="margin-left:8px"
                           @click="copyWlConsoleUrl">复制</el-button>
              </template>
              <span v-else class="comres-muted">客户端未上报（需 deskserialhub 0.4.55+）</span>
            </el-descriptions-item>
            <el-descriptions-item label="端口段">
              {{ wlDetailLocVal('tcp_base_port') != null ? wlDetailLocVal('tcp_base_port') : '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="已分配 TCP 口数">
              {{ wlDetailLocVal('tcp_port_count') != null ? wlDetailLocVal('tcp_port_count') : '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="平台">
              {{ wlDetailLocVal('platform') || (wlDetail.config && wlDetail.config.platform) || '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="客户端版本">
              {{ wlClientVersion(wlDetail) }}
            </el-descriptions-item>
            <el-descriptions-item label="渠道">
              {{ wlDetail.app_channel || '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="最近上报时间">
              <template v-if="wlDetailLocVal('reported_at') || wlDetail.last_heartbeat_at">
                {{ formatLocal(wlDetailLocVal('reported_at') || wlDetail.last_heartbeat_at) }}
              </template>
              <span v-else>—</span>
            </el-descriptions-item>
          </el-descriptions>
        </el-card>

        <el-card style="margin-bottom:16px" shadow="never" class="comres-panel">
          <h3 style="margin-top:0">串口资源</h3>
          <NodeUpdateCheck v-if="me?.role === 'admin' && !me?.assist_id" :node-id="wlDetail.node_id" :request="api" />
          <NodeDiagnostics v-if="diagNode?.diag_v1" :key="wlDetail.node_id"
            :node-id="wlDetail.node_id" :capabilities="diagNode" :request="api"
            :ports="diagNode.ports.map(com => ({ ...(wlDetail.ports || []).find(p => (p.com_name || p.tty || p.com) === com), com }))" />
          <div v-else-if="me?.role === 'admin'" class="comres-muted">远程诊断未就绪 · 请检查版本、HTTPS、节点配对及最近心跳</div>
          <el-alert v-if="!(wlDetail.ports && wlDetail.ports.length)"
                    type="info" :closable="false" show-icon
                    title="无串口资源" class="comres-muted" style="margin-bottom:8px" />
          <el-table :data="wlDetail.ports || []" border size="small"
                    :row-class-name="({ row }) => portHasSerial(row) ? '' : 'comres-no-serial'">
            <el-table-column label="资源" min-width="150">
              <template #default="{ row }">
                <a v-if="portHasSerial(row)" class="wl-com-link" @click="openWlShell(row)">
                  {{ portTcpComLabel(row) }}<span class="wl-com-open">↗</span>
                </a>
                <span v-else class="comres-muted">无串口资源</span>
                <div class="wl-com-sub">
                  {{ row.tty || row.com_name || row.com || '—' }}
                  <span v-if="row.baud"> · {{ row.baud }} 8N1</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="接入方式" min-width="220">
              <template #default="{ row }">
                <span class="wl-endpoint">{{ portEndpointText(row) }}</span>
                <el-button size="small" link type="primary" style="margin-left:4px"
                           :disabled="!portHasSerial(row)"
                           @click="copyPortEndpoint(row)">复制</el-button>
              </template>
            </el-table-column>
            <el-table-column label="来源" min-width="150">
              <template #default="{ row }">
                <el-button size="small" link type="primary" class="wl-source-link"
                           @click="gotoPortSource(row)">{{ portSourceName(row) }}</el-button>
                <div class="wl-com-sub">{{ row.node_id || '—' }}</div>
              </template>
            </el-table-column>
            <el-table-column label="接入设备" min-width="230">
              <template #default="{ row }">
                <template v-if="row.bound_device_id">
                  <template v-if="isBoundDeviceRetired(row)">
                    <span>{{ row.bound_device ? (row.bound_device.name || row.bound_device_id) : row.bound_device_id }}</span>
                    <el-tag type="info" size="small" style="margin-left:4px">已退役</el-tag>
                  </template>
                  <template v-else>
                    <el-button size="small" link type="primary"
                               @click="jumpToDevice(row.bound_device_id)">
                      {{ row.bound_device ? (row.bound_device.name || row.bound_device_id) : row.bound_device_id }}
                    </el-button>
                    <el-tag v-if="row.bound_device && row.bound_device.status" size="small"
                            :type="row.bound_device.status === 'online' ? 'success' : 'info'"
                            style="margin-left:4px">{{ row.bound_device.status }}</el-tag>
                  </template>
                  <div class="wl-com-sub">
                    <span v-if="row.bound_device && row.bound_device.model">
                      {{ row.bound_device.model }}{{ row.bound_device.project ? ' / ' + row.bound_device.project : '' }} ·
                    </span>
                    {{ portMac(row) || '无 MAC' }}
                  </div>
                </template>
                <div v-if="serialTarget(row, wlDetailId)">{{ serialTarget(row, wlDetailId) }}</div>
                <template v-else-if="!row.bound_device_id">
                  <el-tag size="small" type="info">{{ virtualUnknown ? '虚拟绑定待核实' : '未绑定设备' }}</el-tag>
                  <div class="wl-com-sub">
                    {{ portMac(row) ? '指纹 MAC ' + portMac(row) : '等待指纹识别' }}
                  </div>
                </template>
              </template>
            </el-table-column>
            <el-table-column label="状态" min-width="170">
              <template #default="{ row }">
                <el-tag size="small" :type="row.health_state === 'online' ? 'success' : 'info'">
                  {{ row.health_state || '未知' }}
                </el-tag>
                <el-tag v-if="row.fp_verdict" size="small" style="margin-left:4px"
                        :type="fpVerdictMeta(row.fp_verdict).type">
                  指纹 {{ fpVerdictMeta(row.fp_verdict).text }}
                </el-tag>
                <el-tooltip v-if="comresReachLabel(row).ok === false"
                            :content="row.reach_error || 'unreachable'" placement="top">
                  <el-tag size="small" type="danger" style="margin-left:4px">不可达</el-tag>
                </el-tooltip>
                <div class="wl-com-sub">
                  <el-tooltip :content="comresReachLabel(row).tip" placement="top">
                    <span :style="{ color: comresReachLabel(row).ok === true ? '#16a34a' : (comresReachLabel(row).ok === false ? '#dc2626' : undefined) }">
                      连通 {{ comresReachLabel(row).text }}
                    </span>
                  </el-tooltip>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="占用" min-width="170">
              <template #default="{ row }">
                <template v-if="portAllocated(row)">
                  <el-tag size="small" type="warning">已占用</el-tag>
                  <div class="wl-com-sub">{{ portOccupancyLabel(row) }}</div>
                </template>
                <template v-else>
                  <el-tag size="small" type="info">未分配</el-tag>
                  <div class="wl-com-sub">{{ portOccupancyLabel(row) }}</div>
                </template>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="200" fixed="right">
              <template #default="{ row }">
                <el-button v-if="canManageWirelogAssociation()" size="small" link type="danger"
                  @click="selectPortTarget(row)">强制换绑</el-button>
                <el-tooltip :content="portHasFingerprint(row) ? '查看设备指纹' : '该端口未上报指纹'" placement="top">
                  <span style="display:inline-block">
                    <el-button size="small" type="primary" link
                               :disabled="!portHasFingerprint(row)"
                               @click="openFingerprintDrawer(row)">设备信息</el-button>
                  </span>
                </el-tooltip>
                <template v-if="portCanOpen(row)">
                  <el-button size="small" type="primary" link @click="openWlShell(row)">串口 Shell</el-button>
                </template>
              </template>
            </el-table-column>
          </el-table>

          <div class="wl-config-bar">
            <span class="wl-config-title">下发配置<em>（下次心跳生效）</em></span>
            <el-form inline size="small" class="wl-config-form">
              <el-form-item label="心跳">
                <el-select v-model="wlConfigForm.heartbeat_interval_s" style="width:104px">
                  <el-option :value="30" label="30 秒" />
                  <el-option :value="60" label="60 秒" />
                  <el-option :value="120" label="120 秒" />
                </el-select>
              </el-form-item>
              <el-form-item label="日志">
                <el-select v-model="wlConfigForm.log_level" style="width:96px">
                  <el-option value="debug" label="debug" />
                  <el-option value="info" label="info" />
                  <el-option value="warn" label="warn" />
                  <el-option value="error" label="error" />
                </el-select>
              </el-form-item>
              <el-form-item label="保活">
                <el-switch v-model="wlConfigForm.keepalive_enabled" size="small" />
              </el-form-item>
              <el-form-item label="保活周期">
                <el-select v-model="wlConfigForm.keepalive_interval_s" style="width:104px">
                  <el-option :value="30" label="30 秒" />
                  <el-option :value="60" label="60 秒" />
                  <el-option :value="120" label="120 秒" />
                </el-select>
              </el-form-item>
              <el-form-item label="一致性">
                <el-select v-model="wlConfigForm.consistency_interval_s" style="width:104px">
                  <el-option :value="300" label="300 秒" />
                  <el-option :value="600" label="600 秒" />
                  <el-option :value="900" label="900 秒" />
                </el-select>
              </el-form-item>
            </el-form>
            <el-button size="small" type="primary" @click="saveWlConfig">保存并下发</el-button>
          </div>
        </el-card>
        </div>
        </template>

        <!-- 资源池视图：/api/comres/resources → allocated / bound / pool / inactive -->
        <el-card v-else-if="comresTab === 'pool'" shadow="never" class="comres-panel">
          <template #header>
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <span>资源池视图（/api/comres/resources）
                <el-tag size="small" type="warning" style="margin-left:8px">已分配 {{ comresAllocated.length }}</el-tag>
                <el-tag size="small" type="success" style="margin-left:4px">已绑定 {{ comresPortStats.bound }}</el-tag>
                <el-tag size="small" type="info" style="margin-left:4px">池 {{ comresPortStats.pool }}</el-tag>
                <el-tag size="small" type="info" effect="plain" style="margin-left:4px">失效 {{ comresInactive.length }}</el-tag>
                <el-tag size="small" :type="comresReachSummary.fail ? 'danger' : 'success'" style="margin-left:4px">
                  可达 {{ comresReachSummary.ok }}/{{ comresReachSummary.total }}
                </el-tag>
              </span>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <el-switch v-model="comresShowInactiveOnly" size="small"
                           inline-prompt active-text="重复/失效" inactive-text="全部" />
                <el-button size="small" type="warning" plain :loading="comresPruneBusy"
                           @click="runComresPrune">清理无效资源</el-button>
                <el-button size="small" :loading="comresLoading" @click="loadComresResources">刷新资源</el-button>
                <el-button size="small" type="primary" plain :loading="comresReachBusy"
                           @click="runComresReachability">测可达</el-button>
              </div>
            </div>
          </template>
          <el-table :data="comresAllRows" border size="small" stripe v-loading="comresLoading"
                    :row-class-name="comresRowClass" max-height="480">
            <el-table-column label="资源" min-width="140">
              <template #default="{ row }">
                <a v-if="portHasSerial(row) && !row.inactive" class="wl-com-link" @click="openWlShell(row)">
                  {{ portTcpComLabel(row) }}<span class="wl-com-open">↗</span>
                </a>
                <span v-else class="comres-muted">{{ portHasSerial(row) ? portTcpComLabel(row) : '无串口资源' }}</span>
                <div class="wl-com-sub">
                  {{ row.tty || row.com || '—' }}<span v-if="row.baud"> · {{ row.baud }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="接入方式" min-width="210">
              <template #default="{ row }">
                <span class="wl-endpoint">{{ portEndpointText(row) }}</span>
                <el-button size="small" link type="primary" style="margin-left:4px"
                           :disabled="!portHasSerial(row) || row.inactive"
                           @click="copyPortEndpoint(row)">复制</el-button>
              </template>
            </el-table-column>
            <el-table-column label="来源" min-width="150">
              <template #default="{ row }">
                <el-button size="small" link type="primary" class="wl-source-link"
                           @click="gotoPortSource(row)">{{ portSourceName(row) }}</el-button>
                <div class="wl-com-sub">{{ row.node_id }}</div>
              </template>
            </el-table-column>
            <el-table-column label="位置" width="140" show-overflow-tooltip>
              <template #default="{ row }">{{ wlResourceLocationText(row) }}</template>
            </el-table-column>
            <el-table-column label="接入设备" min-width="210">
              <template #default="{ row }">
                <template v-if="row.bound_device_id || row.device_id">
                  <template v-if="isBoundDeviceRetired(row)">
                    <span>{{ row.bound_device ? (row.bound_device.name || row.bound_device_id || row.device_id) : (row.bound_device_id || row.device_id) }}</span>
                    <el-tag type="info" size="small" style="margin-left:4px">已退役</el-tag>
                  </template>
                  <el-button v-else size="small" link type="primary"
                             @click="jumpToDevice(row.bound_device_id || row.device_id)">
                    {{ row.bound_device ? (row.bound_device.name || row.bound_device_id || row.device_id) : (row.bound_device_id || row.device_id) }}
                  </el-button>
                </template>
                <div v-if="serialTarget(row)">{{ serialTarget(row) }}</div>
                <el-tag v-else-if="!row.bound_device_id && !row.device_id" size="small" type="info">
                  {{ virtualUnknown ? '虚拟绑定待核实' : '未绑定' }}
                </el-tag>
                <div class="wl-com-sub">{{ row.mac || '无 MAC' }}</div>
              </template>
            </el-table-column>
            <el-table-column label="状态" min-width="160">
              <template #default="{ row }">
                <el-tag size="small" :type="row.inactive ? 'info' : (row.health_state === 'online' ? 'success' : 'info')">
                  {{ row.inactive ? comresInactiveLabel(row) : (row.health_state || '未知') }}
                </el-tag>
                <el-tag v-if="row.fp_verdict" size="small" style="margin-left:4px"
                        :type="fpVerdictMeta(row.fp_verdict).type">
                  指纹 {{ fpVerdictMeta(row.fp_verdict).text }}
                </el-tag>
                <el-tooltip v-if="comresReachLabel(row).ok === false"
                            :content="row.reach_error || 'unreachable'" placement="top">
                  <el-tag size="small" type="danger" style="margin-left:4px">不可达</el-tag>
                </el-tooltip>
                <div class="wl-com-sub">
                  <el-tooltip :content="comresReachLabel(row).tip" placement="top">
                    <span :style="{ color: comresReachLabel(row).ok === true ? '#16a34a' : (comresReachLabel(row).ok === false ? '#dc2626' : undefined) }">
                      连通 {{ comresReachLabel(row).text }}
                    </span>
                  </el-tooltip>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="占用" min-width="190">
              <template #default="{ row }">
                <el-tag size="small" :type="row.allocated ? 'warning' : 'info'">
                  {{ row.allocated ? '已占用' : '未分配' }}
                </el-tag>
                <div class="wl-com-sub">
                  {{ comresOccupancyLabel(row) }}
                  <span v-if="row.allocated && row.allocated_expire"> · 到期 {{ formatLocal(row.allocated_expire) }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="180" fixed="right">
              <template #default="{ row }">
                <el-tooltip :content="portHasFingerprint(row) ? '查看设备指纹' : '该端口未上报指纹'" placement="top">
                  <span style="display:inline-block">
                    <el-button size="small" type="primary" link
                               :disabled="!portHasFingerprint(row)"
                               @click="openFingerprintDrawer(row)">设备信息</el-button>
                  </span>
                </el-tooltip>
                <el-button v-if="portCanOpen(row) && !row.inactive" size="small" type="primary" link
                           @click="openWlShell(row)">串口 Shell</el-button>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-if="!comresAllRows.length && !comresLoading && !comresError"
                    description="暂无 COMRes 资源" />
          <p class="comres-muted" style="font-size:12px;margin:8px 0 0">
            自检=节点本地探测；可达=TRES 到 endpoint 的连通性；指纹=standalone 上报的设备指纹（fp.v1）。可分配池仅含已授权节点端口。
          </p>
        </el-card>

        <!-- 设备资源包：/api/comres/bundles，ADB 与串口成套 -->
        <el-card v-else-if="comresTab === 'bundles' && SHOW_COMRES_BUNDLES" shadow="never" class="comres-panel">
          <template #header>
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <span>设备资源包（/api/comres/bundles）
                <el-tag size="small" type="success" style="margin-left:8px">
                  成套 {{ bundleData ? bundleData.summary.with_serial : 0 }} 台
                </el-tag>
                <el-tag size="small" type="info" style="margin-left:4px">
                  串口绑定 {{ bundleData ? bundleData.summary.serial_bound : 0 }}
                </el-tag>
                <el-tag size="small" type="warning" effect="plain" style="margin-left:4px">
                  未归属 {{ bundleData ? bundleData.summary.serial_unattached : 0 }}
                </el-tag>
              </span>
              <div style="display:flex;align-items:center;gap:8px">
                <el-switch v-model="bundleOnlySerial" size="small"
                           inline-prompt active-text="有串口" inactive-text="全部" />
                <el-button size="small" :loading="bundleLoading" @click="loadComresBundles">刷新</el-button>
              </div>
            </div>
          </template>
          <el-alert v-if="bundleError" type="error" :closable="false" show-icon
                    :title="'资源包：' + bundleError" style="margin-bottom:10px" />
          <div v-loading="bundleLoading">
            <div v-for="b in bundleRows" :key="b.device_id" class="bundle-card">
              <div class="bundle-head">
                <el-button size="small" link type="primary" @click="jumpToDevice(b.device_id)">
                  {{ b.identity.display_name || b.device_id }}
                </el-button>
                <el-tag size="small" :type="b.status.status === 'available' ? 'success' : 'info'">
                  {{ b.status.status }}
                </el-tag>
                <el-tag size="small" effect="plain">{{ b.status.health_level }}</el-tag>
                <el-tag v-if="b.lease" size="small" type="warning">
                  已租给 {{ b.lease.agent_label || '—' }}
                </el-tag>
                <span class="comres-muted" style="font-size:12px">
                  {{ b.identity.model_name || b.identity.model_class || '未分类' }}
                  · {{ b.identity.mac || '无 MAC' }}
                </span>
              </div>
              <div class="bundle-row">
                <span class="bundle-label">ADB</span>
                <span class="wl-endpoint">{{ b.channels.adb.address }}</span>
                <span class="comres-muted" style="font-size:12px">ip+port</span>
              </div>
              <div v-if="b.channels.serial.length" class="bundle-row" style="align-items:flex-start">
                <span class="bundle-label">串口</span>
                <div style="flex:1">
                  <div v-for="ch in b.channels.serial" :key="ch.com_key" class="bundle-serial">
                    <a class="wl-com-link" @click="openWlShell({
                      node_id: ch.source.node_id, slot: ch.source.slot,
                      node_ip: ch.source.node_ip, tcp_port: ch.tcp_port,
                      com: ch.com, tty: ch.com, baud: ch.baud,
                      endpoint: ch.endpoint, health_state: ch.health_state, inactive: false,
                    })">{{ ch.com }}<span class="wl-com-open">↗</span></a>
                    <span class="wl-endpoint" style="margin-left:8px">{{ bundleSerialEndpoint(ch) }}</span>
                    <el-tag size="small" :type="ch.health_state === 'online' ? 'success' : 'info'"
                            style="margin-left:8px">{{ ch.health_state || '未知' }}</el-tag>
                    <el-tag v-if="ch.fp_verdict" size="small" style="margin-left:4px"
                            :type="fpVerdictMeta(ch.fp_verdict).type">
                      指纹 {{ fpVerdictMeta(ch.fp_verdict).text }}
                    </el-tag>
                    <el-tag v-if="ch.lease_id" size="small" type="warning" style="margin-left:4px">
                      随设备租用
                    </el-tag>
                    <el-button size="small" type="danger" plain style="margin-left:8px"
                               @click="openRecover(b, ch)">串口恢复</el-button>
                    <span class="comres-muted" style="font-size:12px;margin-left:8px">
                      {{ ch.baud ? ch.baud + ' baud' : '' }}
                    </span>
                    <div class="wl-com-sub">
                      来源
                      <el-button size="small" link type="primary" @click="gotoPortSource({
                        node_id: ch.source.node_id, node_ip: ch.source.node_ip, slot: ch.source.slot,
                      })">{{ ch.source.display_name }}</el-button>
                      <span style="margin-left:6px">{{ ch.source.node_id }}</span>
                    </div>
                  </div>
                </div>
              </div>
              <div v-else class="bundle-row">
                <span class="bundle-label">串口</span>
                <span class="comres-muted">未绑定（先从资源池分配或等待自动匹配）</span>
              </div>
            </div>
            <el-empty v-if="!bundleRows.length && !bundleLoading" description="暂无设备资源包" />
          </div>
          <p class="comres-muted" style="font-size:12px;margin:8px 0 0">
            一套设备 = ADB 通道 + 其名下的 TCP COM；来源只做溯源，点节点名可跳回节点视图。
            ADB 不通时用同套串口登录排障（串口恢复入口下一步接入）。
          </p>
        </el-card>

        <el-drawer v-model="fpDrawer" :title="fpDrawerTitle" size="660px" direction="rtl">
          <div v-loading="fpDrawerLoading">
            <template v-if="fpDrawerData && fpDrawerData.fingerprint">
              <div class="fp-summary">
                <el-tag size="small" :type="fpVerdictMeta(fpDrawerData.fp_verdict || fpDrawerData.fingerprint.verdict).type">
                  {{ fpVerdictMeta(fpDrawerData.fp_verdict || fpDrawerData.fingerprint.verdict).text }}
                </el-tag>
                <span class="fp-summary-text">
                  {{ fpDrawerData.fingerprint.schema || 'fp.v1' }}
                  <span v-if="fpDrawerData.fingerprint.pattern_id"> · {{ fpDrawerData.fingerprint.pattern_id }}</span>
                </span>
                <span class="fp-summary-time">{{ fpDrawerData.fingerprint.collected_at || '—' }}</span>
              </div>

              <div class="fp-grid">
                <el-card shadow="never" class="fp-section-card">
                  <template #header><span>标识</span></template>
                  <el-descriptions :column="1" size="small" border class="fp-desc">
                    <el-descriptions-item label="SN">{{ (fpDrawerData.fingerprint.identity && fpDrawerData.fingerprint.identity.sn) || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="主 MAC">{{ (fpDrawerData.fingerprint.identity && fpDrawerData.fingerprint.identity.mac) || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="主 IP">{{ (fpDrawerData.fingerprint.identity && fpDrawerData.fingerprint.identity.ip) || '—' }}</el-descriptions-item>
                  </el-descriptions>
                </el-card>

                <el-card shadow="never" class="fp-section-card">
                  <template #header><span>系统</span></template>
                  <el-descriptions :column="1" size="small" border class="fp-desc">
                    <el-descriptions-item label="OS">{{ (fpDrawerData.fingerprint.system && fpDrawerData.fingerprint.system.os) || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="内核">{{ (fpDrawerData.fingerprint.system && fpDrawerData.fingerprint.system.kernel) || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="主机名">{{ (fpDrawerData.fingerprint.system && fpDrawerData.fingerprint.system.hostname) || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="项目">{{ (fpDrawerData.fingerprint.system && fpDrawerData.fingerprint.system.project) || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="型号">{{ (fpDrawerData.fingerprint.system && fpDrawerData.fingerprint.system.model) || '—' }}</el-descriptions-item>
                  </el-descriptions>
                </el-card>
              </div>

              <el-card shadow="never" class="fp-section-card">
                <template #header><span>网卡</span></template>
                <el-table v-if="fpNetRows(fpDrawerData.fingerprint).length"
                          :data="fpNetRows(fpDrawerData.fingerprint)" size="small" border class="fp-net-table">
                  <el-table-column label="接口" min-width="90">
                    <template #default="{ row }">
                      {{ row.iface || '—' }}
                      <el-tag v-if="row.primary" size="small" type="success" style="margin-left:4px">主</el-tag>
                    </template>
                  </el-table-column>
                  <el-table-column prop="mac" label="MAC" min-width="140" show-overflow-tooltip />
                  <el-table-column prop="ip" label="IP" min-width="120" show-overflow-tooltip />
                  <el-table-column label="up" width="56">
                    <template #default="{ row }">{{ row.up === true ? '是' : (row.up === false ? '否' : '—') }}</template>
                  </el-table-column>
                </el-table>
                <div v-else class="fp-empty-line">未上报网卡信息（指纹判定为 partial 时常见，设备侧可能未回全）</div>
              </el-card>

              <el-card shadow="never" class="fp-section-card">
                <template #header><span>构建</span></template>
                <el-descriptions :column="1" size="small" border class="fp-desc fp-desc-mono">
                  <el-descriptions-item label="build_info"><span class="mono">{{ (fpDrawerData.fingerprint.system && fpDrawerData.fingerprint.system.build_info) || '—' }}</span></el-descriptions-item>
                  <el-descriptions-item label="proc_version"><span class="mono">{{ (fpDrawerData.fingerprint.system && fpDrawerData.fingerprint.system.proc_version) || '—' }}</span></el-descriptions-item>
                  <el-descriptions-item label="uname"><span class="mono">{{ (fpDrawerData.fingerprint.system && fpDrawerData.fingerprint.system.uname) || '—' }}</span></el-descriptions-item>
                </el-descriptions>
              </el-card>

              <el-collapse class="fp-raw-collapse">
                <el-collapse-item title="原始输出（raw + errors）" name="raw">
                  <pre class="fp-raw mono">{{ JSON.stringify({
                    raw: fpDrawerData.fingerprint.raw || null,
                    errors: fpDrawerData.fingerprint.errors || [],
                  }, null, 2) }}</pre>
                </el-collapse-item>
              </el-collapse>
            </template>
            <el-empty v-else description="该端口未上报指纹" />
          </div>
        </el-drawer>

        <el-drawer v-model="comresAuthDrawer" title="COMRes 授权" size="520px" direction="rtl">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">
            <div>
              <div style="font-weight:600;margin-bottom:4px">自动批准</div>
              <div class="comres-muted" style="font-size:12px">关闭后客户端申请进入待审，需人工批准</div>
            </div>
            <el-switch :disabled="me.temporary" :model-value="comresAutoApprove" @change="toggleComresAutoApprove" />
          </div>
          <div style="display:flex;gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap">
            <el-radio-group v-model="comresAuthFilter" size="small" @change="loadComresApplications">
              <el-radio-button value="all">全部</el-radio-button>
              <el-radio-button value="pending">待审</el-radio-button>
              <el-radio-button value="approved">已授权</el-radio-button>
              <el-radio-button value="rejected">已拒绝</el-radio-button>
              <el-radio-button value="revoked">已撤销</el-radio-button>
            </el-radio-group>
            <el-button size="small" :loading="comresAuthLoading" @click="loadComresApplications">刷新</el-button>
          </div>
          <el-alert v-if="comresAuthError" type="error" :closable="false" show-icon
                    :title="comresAuthError" style="margin-bottom:10px" />
          <div v-loading="comresAuthLoading">
            <el-empty v-if="!comresAuthItems.length && !comresAuthLoading && !comresAuthError"
                      description="暂无申请记录" />
            <div v-for="row in comresAuthItems" :key="row.request_id" class="comres-auth-card">
              <div style="display:flex;justify-content:space-between;gap:8px;align-items:flex-start">
                <div>
                  <div style="font-weight:600">{{ row.display_name || '未命名' }}</div>
                  <div class="comres-muted" style="font-size:12px;margin-top:2px">
                    client {{ shortClientId(row.client_id) }}
                    · IP {{ row.source_ip || '—' }}
                    · {{ row.model_class || '机型未知' }}
                    <template v-if="row.source === 'enroll' || (row.client_id || '').startsWith('enroll:')">
                      · 预置 token
                    </template>
                  </div>
                  <div class="comres-muted" style="font-size:12px;margin-top:2px">
                    首次 {{ formatLocal(row.first_seen_at) }} · 申请 {{ row.request_count }} 次
                  </div>
                </div>
                <el-tag size="small" :type="wlAuthBadge(row.status).type">
                  {{ (row.source === 'enroll' || (row.client_id || '').startsWith('enroll:')) && row.status === 'approved'
                    ? '已批准'
                    : wlAuthBadge(row.status).label }}
                </el-tag>
              </div>
              <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
                <template v-if="row.status === 'pending'">
                  <el-button size="small" type="primary"
                             :loading="comresAuthBusyId === row.request_id"
                             v-if="!me.temporary" @click="comresApprove(row)">批准</el-button>
                  <el-button size="small" type="danger" plain
                             :loading="comresAuthBusyId === row.request_id"
                             @click="comresReject(row)">拒绝</el-button>
                </template>
                <el-button v-if="row.status === 'approved'" size="small" type="warning" plain
                           :loading="comresAuthBusyId === row.request_id"
                           @click="comresRevoke(row)">撤销</el-button>
                <span v-if="row.status === 'rejected'" class="comres-muted" style="font-size:12px">
                  原因：{{ row.reject_reason || '—' }}
                </span>
              </div>
            </div>
          </div>
        </el-drawer>
          </el-tab-pane>

          <el-tab-pane label="PowerRes" name="powerres">
        <!-- PowerRes：节点视图 / 资源视图 / 设置 -->
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;gap:12px;flex-wrap:wrap">
          <h2 style="margin:0">PowerRes</h2>
          <div v-if="!prUnsupported" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <el-button size="small" :loading="prLoading" @click="refreshPowerRes">刷新</el-button>
          </div>
        </div>

        <div class="comres-subtabs" role="tablist" aria-label="PowerRes 视图" style="margin-bottom:12px">
          <button
            v-for="t in PR_TABS"
            :key="t.key"
            type="button"
            role="tab"
            class="comres-subtab"
            :class="{ 'is-active': prTab === t.key }"
            :aria-selected="prTab === t.key"
            @click="switchPrTab(t.key)"
          >{{ t.label }}</button>
        </div>

        <div
          v-if="prUnsupported"
          style="display:flex;align-items:center;justify-content:center;min-height:280px;padding:24px"
        >
          <div style="text-align:center;max-width:420px;color:var(--el-text-color-regular);line-height:1.6">
            {{ PR_UNSUPPORTED_HINT }}
          </div>
        </div>

        <template v-else>
          <el-alert v-if="prError" type="error" :closable="false" show-icon
                    :title="'PowerRes：' + prError" style="margin-bottom:10px" />

          <el-alert v-if="!prError && prPollLastFail" type="warning" :closable="false" show-icon
                    title="最近刷新失败，重试中" style="margin-bottom:10px" />

          <el-alert
            v-else-if="!prLoading && !(prNodes || []).length"
            type="info"
            :closable="false"
            show-icon
            :title="PR_NO_NODES_HINT"
            style="margin-bottom:10px"
          />

          <el-alert
            v-if="!prUnsupported && me.role !== 'admin' && prTab !== 'settings'"
            type="info"
            :closable="false"
            show-icon
            title="绑定关系由管理员维护；你可对已绑定到你设备的通道执行电源动作"
            style="margin-bottom:10px"
          />

          <!-- 节点视图 -->
          <el-card v-if="prTab === 'nodes'" shadow="never" class="comres-panel" v-loading="prLoading">
            <template #header>
              <span>节点视图（/api/powerres/overview）</span>
            </template>
            <el-table :data="prNodes" border size="small" stripe
                      @row-click="drillPrNode">
              <el-table-column prop="display_name" label="节点" min-width="160" show-overflow-tooltip>
                <template #default="{ row }">
                  <el-link type="primary" :underline="false"
                           @click.stop="drillPrNode(row)">
                    {{ row.display_name || row.node_id }}
                  </el-link>
                  <div class="wl-com-sub">{{ row.node_id }}</div>
                </template>
              </el-table-column>
              <el-table-column label="电源设备" width="110">
                <template #default="{ row }">{{ row.devices != null ? row.devices : '—' }}</template>
              </el-table-column>
              <el-table-column label="通道" width="90">
                <template #default="{ row }">{{ row.channels != null ? row.channels : '—' }}</template>
              </el-table-column>
              <el-table-column label="已绑定" width="90">
                <template #default="{ row }">{{ prDeviceOverview.filter(d => d.node_id === row.node_id).reduce((n, d) => n + d.bound_channels, 0) }}</template>
              </el-table-column>
              <el-table-column label="在线设备" width="110">
                <template #default="{ row }">
                  {{ (prDeviceOverview || []).filter(d => d.node_id === row.node_id && d.status === 'online').length }}
                  /
                  {{ (prDeviceOverview || []).filter(d => d.node_id === row.node_id).length }}
                </template>
              </el-table-column>
            </el-table>
            <el-empty v-if="!prLoading && !(prNodes || []).length" :description="PR_NO_NODES_HINT" />
          </el-card>

          <!-- 资源视图：插线板总览 + 选中详情 -->
          <template v-else-if="prTab === 'pool'">
            <el-card shadow="never" class="comres-panel" v-loading="prLoading" style="margin-bottom:12px">
              <template #header>
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                  <span>插线板总览
                    <el-tag v-if="prPoolNodeFilter" size="small" type="info" style="margin-left:8px" closable
                            @close="clearPrPoolNodeFilter">
                      节点 {{ prNodeDisplayName(prPoolNodeFilter) }}
                    </el-tag>
                  </span>
                  <el-input
                    v-model="prDevSearch"
                    size="small"
                    clearable
                    placeholder="搜索 ID / 名称 / 位置"
                    style="width:240px"
                  />
                </div>
              </template>
              <el-table
                :data="prFilteredDevices"
                border
                size="small"
                stripe
                highlight-current-row
                :row-class-name="({ row }) => prDeviceKey(row) === prSelectedKey ? 'pr-row-selected' : ''"
                @row-click="selectPrDevice"
              >
                <el-table-column prop="power_dev" label="设备 ID" min-width="110" show-overflow-tooltip />
                <el-table-column prop="name" label="名称" min-width="100" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.name || '—' }}</template>
                </el-table-column>
                <el-table-column label="位置" min-width="120" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.location || '—' }}</template>
                </el-table-column>
                <el-table-column label="驱动/机型" min-width="140" show-overflow-tooltip>
                  <template #default="{ row }">
                    {{ [row.driver, row.com].filter(Boolean).join(' · ') || '—' }}
                  </template>
                </el-table-column>
                <el-table-column prop="com" label="COM" width="90" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.com || '—' }}</template>
                </el-table-column>
                <el-table-column label="通道数" width="80">
                  <template #default="{ row }">{{ row.channels }}</template>
                </el-table-column>
                <el-table-column label="在线状态" width="220">
                  <template #default="{ row }">
                    <el-tag size="small" :type="prDeviceStatusMeta(row.status).type"
                            :title="row.error || undefined">
                      {{ prOnlineSummary(row) }}
                    </el-tag>
                    <div v-if="prStaleAlertText(row)" style="margin-top:4px">
                      <el-tag size="small" :type="row.disabled_reason === 'device_absent' || row.device_state === 'absent' ? 'danger' : 'warning'" effect="plain"
                              :title="prStaleAlertText(row)">
                        {{ prStaleAlertText(row) }}
                      </el-tag>
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="已绑定" width="90">
                  <template #default="{ row }">{{ row.bound_channels }}</template>
                </el-table-column>
                <el-table-column label="所属节点" min-width="140" show-overflow-tooltip>
                  <template #default="{ row }">{{ prNodeDisplayName(row.node_id) }}</template>
                </el-table-column>
                <el-table-column v-if="me.role === 'admin'" label="操作" width="86" fixed="right">
                  <template #default="{ row }">
                    <el-button v-if="row.status === 'absent'" link type="danger" size="small"
                      :disabled="removingPower" @click.stop="removeAbsentPower(row)">删除</el-button>
                  </template>
                </el-table-column>
              </el-table>
              <el-empty
                v-if="!prLoading && !(prFilteredDevices || []).length"
                :description="(prNodes || []).length ? '暂无电源设备' : PR_NO_NODES_HINT"
              />
            </el-card>

            <el-card v-if="prSelectedDevice" shadow="never" class="comres-panel">
              <template #header>
                <div style="display:flex;justify-content:space-between;align-items:center">
                  <span>插线板详情：{{ prSelectedDevice.power_dev }}
                    <span v-if="prSelectedDevice.name" class="comres-muted">（{{ prSelectedDevice.name }}）</span>
                  </span>
                  <span>
                    <el-button v-if="me.role === 'admin' && prSelectedDevice.status === 'absent'"
                      size="small" type="danger" plain :disabled="removingPower"
                      @click="removeAbsentPower(prSelectedDevice)">删除失效插线板</el-button>
                    <el-button size="small" link @click="selectPrDevice(null)">清除选中</el-button>
                  </span>
                </div>
              </template>
              <el-descriptions :column="2" border size="small" style="margin-bottom:12px">
                <el-descriptions-item label="位置">{{ prSelectedDevice.location || '—' }}</el-descriptions-item>
                <el-descriptions-item label="所属节点">{{ prNodeDisplayName(prSelectedDevice.node_id) }}</el-descriptions-item>
                <el-descriptions-item label="驱动与 COM">
                  {{ [prSelectedDevice.driver, prSelectedDevice.com].filter(Boolean).join(' · ') || '—' }}
                </el-descriptions-item>
                <el-descriptions-item label="通道数">{{ prSelectedDevice.channels }}</el-descriptions-item>
                <el-descriptions-item label="端点基址" :span="2">
                  <span class="mono">{{ (prSelectedChannels[0] && prSelectedChannels[0].endpoint) || '—' }}</span>
                </el-descriptions-item>
              </el-descriptions>
              <el-table :data="prSelectedChannels" border size="small" stripe>
                <el-table-column label="通道" width="80">
                  <template #default="{ row }">CH{{ row.channel }}</template>
                </el-table-column>
                <el-table-column prop="endpoint" label="端点" min-width="160" show-overflow-tooltip />
                <el-table-column label="位置" min-width="120" show-overflow-tooltip>
                  <template #default="{ row }">{{ prLocationText(row) }}</template>
                </el-table-column>
                <el-table-column label="状态" width="220">
                  <template #default="{ row }">
                    <div style="display:flex;flex-direction:column;gap:2px;line-height:1.3">
                      <el-tag size="small" :type="prChannelHealthMeta(row).type"
                              :title="row.state ? ('state=' + row.state) : undefined">
                        {{ prChannelHealthMeta(row).text }}
                      </el-tag>
                      <span class="comres-muted" style="font-size:11px">
                        <el-tag size="small" :type="prStateSrcTag(row).type" effect="plain"
                                style="margin-right:4px">{{ prStateSrcTag(row).text }}</el-tag>
                        <span v-if="prStateAgeText(row)">{{ prStateAgeText(row) }}</span>
                        <el-tag v-if="prStateStaleMark(row)" size="small" type="info"
                                style="margin-left:4px">待确认</el-tag>
                        <span v-if="row.state" style="margin-left:4px">{{ row.state }}</span>
                      </span>
                      <el-tag v-if="prStaleAlertText(row)" size="small"
                              :type="row.disabled_reason === 'device_absent' || row.channel_health === 'hub_absent' ? 'danger' : 'warning'"
                              effect="plain"
                              style="align-self:flex-start;max-width:100%;white-space:normal;height:auto"
                              :title="prStaleAlertText(row)">
                        {{ prStaleAlertText(row) }}
                      </el-tag>
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="绑定目标" min-width="160" show-overflow-tooltip>
                  <template #default="{ row }">
                    <template v-if="prRowBound(row)">
                      <a class="pr-device-link" href="javascript:;"
                         @click.prevent="openPrDevicePage(prBoundDeviceId(row))">
                        {{ prDeviceName(prBoundDeviceId(row)) || prBoundDeviceId(row) }}
                      </a>
                      <span v-if="prBoundSlot(row) != null" class="comres-muted">({{ prBoundSlot(row) }})</span>
                    </template>
                    <span v-if="prVirtualTarget(row)"> {{ prVirtualTarget(row) }}</span>
                    <span v-else-if="!prRowBound(row)">{{ virtualUnknown ? '虚拟绑定待核实' : '-' }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="操作" min-width="280" fixed="right">
                  <template #default="{ row }">
                    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:4px">
                      <el-tooltip v-if="prBlockedReason(row)" :content="prBlockedReason(row)" placement="top">
                        <span style="display:inline-flex;gap:4px;align-items:center">
                          <el-switch size="small" disabled :model-value="prSwitchOn(row)" />
                          <el-button size="small" disabled>重启</el-button>
                        </span>
                      </el-tooltip>
                      <el-tooltip v-else-if="!prRowBound(row) && me.role !== 'admin'" content="请先绑定目标设备" placement="top">
                        <span style="display:inline-flex;gap:4px;align-items:center">
                          <el-switch size="small" disabled :model-value="prSwitchOn(row)" />
                          <el-button size="small" disabled>重启</el-button>
                        </span>
                      </el-tooltip>
                      <el-tooltip v-else-if="prRowBound(row) && !prBindingEnabled(row)" content="该通道已停用" placement="top">
                        <span style="display:inline-flex;gap:4px;align-items:center">
                          <el-switch size="small" disabled :model-value="prSwitchOn(row)" />
                          <el-button size="small" disabled>重启</el-button>
                        </span>
                      </el-tooltip>
                      <el-tooltip v-else-if="prRowBound(row) && prActionLeaseBlocked(row)" content="需持有目标设备租约" placement="top">
                        <span style="display:inline-flex;gap:4px;align-items:center">
                          <el-switch size="small" disabled :model-value="prSwitchOn(row)" />
                          <el-button size="small" disabled>重启</el-button>
                        </span>
                      </el-tooltip>
                      <span v-else style="display:inline-flex;gap:4px;flex-wrap:wrap;align-items:center">
                        <el-switch
                          size="small"
                          :model-value="prSwitchOn(row)"
                          :disabled="!prSwitchKnown(row) || prIsActionBusy(row)"
                          :loading="prIsActionBusy(row)"
                          @change="(v) => onPrPowerSwitch(row, v)"
                        />
                        <el-button size="small" :loading="prIsActionBusy(row)" :disabled="prIsActionBusy(row)"
                                   @click="doPrPowerCycle(row)">重启</el-button>
                        <el-button v-if="!prRowBound(row) && me.role === 'admin'" size="small" type="primary" link
                                   :disabled="!row.endpoint || !!prBlockedReason(row)" @click="openPrBind(row)">绑定</el-button>
                        <el-button v-else-if="me.role === 'admin'" size="small" type="danger" link
                                   :disabled="prIsActionBusy(row)" @click="doPrUnbind(row)">解绑</el-button>
                      </span>
                    </div>
                  </template>
                </el-table-column>
              </el-table>
            </el-card>
            <el-alert v-else type="info" :closable="false" show-icon
                      title="点击上方插线板一行可查看通道状态与绑定" style="margin-top:4px" />
          </template>

          <!-- 设置：统计 + 手工添加 + 按节点通道表 -->
          <template v-else-if="prTab === 'settings'">
            <el-card shadow="never" class="comres-panel" style="margin-bottom:12px">
              <template #header><span>PowerRes 设置</span></template>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px">
                <el-tag size="small" type="info">设备 {{ prStats.devices }}</el-tag>
                <el-tag size="small" type="info">通道 {{ prStats.channels }}</el-tag>
                <el-tag size="small" :type="prStats.bound ? 'success' : 'info'">已绑定 {{ prStats.bound }}</el-tag>
                <el-button v-if="me.role === 'admin'" size="small" type="primary" plain
                           :disabled="prUnsupported" @click="openPrAdd">手工添加资源</el-button>
              </div>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <el-select
                  v-model="prNodeId"
                  placeholder="按节点筛选通道表"
                  filterable
                  clearable
                  style="width:280px"
                  @change="onPrNodeChange"
                >
                  <el-option
                    v-for="n in prNodes"
                    :key="n.node_id"
                    :label="(n.display_name || n.node_id) + ' (' + n.node_id + ')'"
                    :value="n.node_id"
                  />
                </el-select>
              </div>
            </el-card>
            <el-card shadow="never" class="comres-panel" v-loading="prLoading">
              <template #header>
                <div style="display:flex;justify-content:space-between;align-items:center">
                  <span>通道表（/api/powerres/inventory）</span>
                  <el-button v-if="me.role === 'admin'" size="small" type="primary" plain
                             :disabled="!prHasRefreshable" @click="doPrRefreshAll">刷新整台</el-button>
                </div>
              </template>
              <el-empty
                v-if="!prLoading && prNodeId && !(prItems || []).length && !prError"
                description="该节点暂无电源资源，可点「手工添加资源」建档"
              />
              <el-empty
                v-else-if="!prLoading && !prNodeId"
                :description="(prNodes || []).length ? '请选择节点以查看电源通道' : PR_NO_NODES_HINT"
              />
              <el-table
                v-else-if="(prItems || []).length"
                :data="prItems"
                border
                size="small"
                stripe
              >
                <el-table-column prop="power_dev" label="电源设备" min-width="120" show-overflow-tooltip />
                <el-table-column prop="name" label="名称" min-width="100" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.name || '—' }}</template>
                </el-table-column>
                <el-table-column prop="com" label="COM" width="90" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.com || '—' }}</template>
                </el-table-column>
                <el-table-column label="通道" width="80">
                  <template #default="{ row }">CH{{ row.channel }}</template>
                </el-table-column>
                <el-table-column prop="endpoint" label="端点" min-width="160" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.endpoint || '—' }}</template>
                </el-table-column>
                <el-table-column label="位置" min-width="120" show-overflow-tooltip>
                  <template #default="{ row }">{{ prLocationText(row) }}</template>
                </el-table-column>
                <el-table-column label="来源" min-width="140" show-overflow-tooltip>
                  <template #default="{ row }">{{ prSourceText(row) || '—' }}</template>
                </el-table-column>
                <el-table-column label="当前状态" min-width="220">
                  <template #default="{ row }">
                    <div style="display:flex;flex-direction:column;gap:2px;line-height:1.3">
                      <el-tag size="small" :type="prChannelHealthMeta(row).type"
                              :title="row.state ? ('state=' + row.state) : undefined">
                        {{ prChannelHealthMeta(row).text }}
                      </el-tag>
                      <span class="comres-muted" style="font-size:11px">
                        <el-tag size="small" :type="prStateSrcTag(row).type" effect="plain"
                                style="margin-right:4px">{{ prStateSrcTag(row).text }}</el-tag>
                        <span v-if="prStateAgeText(row)">{{ prStateAgeText(row) }}</span>
                        <el-tag v-if="prStateStaleMark(row)" size="small" type="info"
                                style="margin-left:4px">待确认</el-tag>
                        <span v-if="row.state" style="margin-left:4px">{{ row.state }}</span>
                      </span>
                      <el-tag v-if="prStaleAlertText(row)" size="small"
                              :type="row.disabled_reason === 'device_absent' || row.channel_health === 'hub_absent' ? 'danger' : 'warning'"
                              effect="plain"
                              style="align-self:flex-start;max-width:100%;white-space:normal;height:auto"
                              :title="prStaleAlertText(row)">
                        {{ prStaleAlertText(row) }}
                      </el-tag>
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="通道状态" width="180">
                  <template #default="{ row }">
                    <el-tag size="small" :type="prStateTag(row).type"
                            :title="prBlockedReason(row) || prLeaseText(row) || undefined">
                      {{ prStateTag(row).text }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="绑定目标" min-width="160" show-overflow-tooltip>
                  <template #default="{ row }">
                    <template v-if="prRowBound(row)">
                      <a class="pr-device-link" href="javascript:;"
                         :title="'设备详情 ' + prBoundDeviceId(row)"
                         @click.prevent="openPrDevicePage(prBoundDeviceId(row))"
                      >{{ prDeviceName(prBoundDeviceId(row)) || prBoundDeviceId(row) }}</a>
                      <span v-if="prBoundSlot(row) != null" class="comres-muted">({{ prBoundSlot(row) }})</span>
                    </template>
                    <span v-if="prVirtualTarget(row)"> {{ prVirtualTarget(row) }}</span>
                    <span v-else-if="!prRowBound(row)">{{ virtualUnknown ? '虚拟绑定待核实' : '-' }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="操作" min-width="380" fixed="right">
                  <template #default="{ row }">
                    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:4px">
                      <el-tooltip v-if="prBlockedReason(row)" :content="prBlockedReason(row)" placement="top">
                        <span style="display:inline-flex;gap:4px;align-items:center">
                          <el-switch size="small" disabled :model-value="prSwitchOn(row)" />
                          <el-button size="small" disabled>重启</el-button>
                        </span>
                      </el-tooltip>
                      <el-tooltip v-else-if="!prRowBound(row) && me.role !== 'admin'" content="请先绑定目标设备" placement="top">
                        <span style="display:inline-flex;gap:4px;align-items:center">
                          <el-switch size="small" disabled :model-value="prSwitchOn(row)" />
                          <el-button size="small" disabled>重启</el-button>
                        </span>
                      </el-tooltip>
                      <el-tooltip v-else-if="prRowBound(row) && !prBindingEnabled(row)" content="该通道已停用" placement="top">
                        <span style="display:inline-flex;gap:4px;align-items:center">
                          <el-switch size="small" disabled :model-value="prSwitchOn(row)" />
                          <el-button size="small" disabled>重启</el-button>
                        </span>
                      </el-tooltip>
                      <el-tooltip v-else-if="prRowBound(row) && prActionLeaseBlocked(row)" content="需持有目标设备租约" placement="top">
                        <span style="display:inline-flex;gap:4px;align-items:center">
                          <el-switch size="small" disabled :model-value="prSwitchOn(row)" />
                          <el-button size="small" disabled>重启</el-button>
                        </span>
                      </el-tooltip>
                      <span v-else style="display:inline-flex;gap:4px;flex-wrap:wrap;align-items:center">
                        <el-tooltip :disabled="prSwitchKnown(row)" content="状态未知（等待端侧上报/心跳）" placement="top">
                          <span style="display:inline-flex;align-items:center">
                            <el-switch size="small" :model-value="prSwitchOn(row)"
                                       :disabled="!prSwitchKnown(row) || prIsActionBusy(row)"
                                       :loading="prIsActionBusy(row)"
                                       @change="(v) => onPrPowerSwitch(row, v)" />
                          </span>
                        </el-tooltip>
                        <el-button size="small" :loading="prIsActionBusy(row)" :disabled="prIsActionBusy(row)"
                                   @click="doPrPowerCycle(row)">重启</el-button>
                        <el-input-number size="small" :model-value="prGetHoldMs(row)" :min="500" :max="30000"
                                         :step="500" controls-position="right" style="width:110px"
                                         :disabled="prIsActionBusy(row) || prHoldFollowsHub(row)"
                                         @update:model-value="(v) => prSetHoldMs(row, v)" />
                        <span class="comres-muted" style="font-size:11px">
                          {{ prHoldFollowsHub(row) ? 'ms·跟随端侧' : 'ms' }}
                        </span>
                        <el-tooltip v-if="me.role === 'admin' && !prRefreshable(row)"
                                    :content="prRefreshDisabledReason(row)" placement="top">
                          <span style="display:inline-flex">
                            <el-button size="small" disabled>刷新状态</el-button>
                          </span>
                        </el-tooltip>
                        <el-button v-else-if="me.role === 'admin'" size="small"
                                   :loading="prIsActionBusy(row)" :disabled="prIsActionBusy(row)"
                                   @click="doPrRefreshState(row)">刷新状态</el-button>
                        <el-button v-if="me.role === 'admin'" size="small" link type="primary"
                                   :loading="prIsActionBusy(row)" :disabled="prIsActionBusy(row)"
                                   @click="doPrPowerQuery(row)">查询</el-button>
                        <el-button v-if="me.role === 'admin'" size="small"
                                   :disabled="prIsActionBusy(row) || !prBindingEnabled(row)"
                                   @click="openPrRebootDlg(row)">重启测试</el-button>
                        <el-button v-if="prFailPhase(row) === 'power_on'" size="small" type="danger" plain
                                   :loading="prIsActionBusy(row)" :disabled="prIsActionBusy(row)"
                                   @click="doPrCompensateOn(row)">补偿开</el-button>
                      </span>
                      <span v-if="prVirtualTarget(row)" class="comres-muted">虚拟设备中管理</span>
                      <el-tooltip v-else-if="!prRowBound(row) && me.role === 'admin' && prBlockedReason(row)"
                                  :content="prBlockedReason(row)" placement="top">
                        <span style="display:inline-flex">
                          <el-button size="small" type="primary" link disabled>绑定</el-button>
                        </span>
                      </el-tooltip>
                      <el-button v-else-if="!prRowBound(row) && me.role === 'admin'" size="small" type="primary" link
                                 :disabled="!row.endpoint" @click="openPrBind(row)">绑定</el-button>
                      <el-button v-else-if="me.role === 'admin'" size="small" type="danger" link
                                 :disabled="prIsActionBusy(row)" @click="doPrUnbind(row)">解绑</el-button>
                    </div>
                  </template>
                </el-table-column>
              </el-table>
            </el-card>
          </template>
        </template>

        <el-dialog v-model="prBindDlg.visible" title="绑定电源通道" width="600px" append-to-body>
          <el-form label-width="110px" size="small">
            <el-form-item label="电源设备">
              <span>{{ prBindDlg.power_dev }}</span>
              <span v-if="prBindDlg.name" class="comres-muted" style="margin-left:8px">{{ prBindDlg.name }}</span>
              <span v-if="prBindDlg.driver" class="comres-muted" style="margin-left:8px">{{ prBindDlg.driver }}</span>
            </el-form-item>
            <el-form-item label="通道">
              <span>CH{{ prBindDlg.channel }}</span>
            </el-form-item>
            <el-form-item label="端点">
              <span class="mono">{{ prBindDlg.endpoint || '—' }}</span>
            </el-form-item>
            <el-form-item label="COM">
              <span>{{ prBindDlg.com || '—' }}</span>
            </el-form-item>
            <el-form-item label="位置">
              <span v-if="prBindDlg.location">{{ prBindDlg.location }}</span>
              <span v-else>
                <span class="comres-muted">未登记位置</span>
                <span class="comres-muted" style="font-size:11px;margin-left:6px">可在 deskserialhub 设置里登记</span>
              </span>
            </el-form-item>
            <el-form-item label="筛选">
              <div class="pr-bind-filters">
                <el-select
                  v-model="prBindDlg.modelFilter"
                  size="small"
                  clearable
                  placeholder="全部机型"
                  style="width:160px"
                >
                  <el-option label="全部机型" value="" />
                  <el-option
                    v-for="m in prBindModelOptions"
                    :key="m"
                    :label="m"
                    :value="m"
                  />
                </el-select>
                <el-input
                  v-model="prBindDlg.keyword"
                  size="small"
                  clearable
                  placeholder="ID / 名称 / 位置 / 负责人 / ADB"
                  style="flex:1;min-width:160px"
                />
              </div>
            </el-form-item>
            <el-form-item label="目标设备" required>
              <el-select
                v-model="prBindDlg.device_id"
                filterable
                size="small"
                placeholder="选择被测设备"
                style="width:100%"
                :loading="prBindDlg.bindingsLoading"
              >
                <template #empty>
                  <el-empty description="无匹配设备" :image-size="48" />
                </template>
                <el-option
                  v-for="d in prDeviceOptions"
                  :disabled="d.powerBound >= 3 && d.device_id !== prBindDlg.originalDeviceId"
                  :key="d.device_id"
                  :label="d.label"
                  :value="d.device_id"
                />
              </el-select>
            </el-form-item>
            <el-form-item label="label">
              <el-input v-model="prBindDlg.label" size="small" placeholder="可选；默认 power_dev CHn" clearable />
            </el-form-item>
            <el-form-item label="slot">
              <el-input
                v-model="prBindDlg.slot"
                size="small"
                :placeholder="'留空=自动分配 1..' + PR_SLOT_MAX"
                clearable
              />
            </el-form-item>
          </el-form>
          <div class="comres-muted" style="font-size:12px;margin-top:4px">
            绑定后控制权跟随设备：管理员直控，其他人需持该设备租约
          </div>
          <template #footer>
            <el-button size="small" @click="prBindDlg.visible = false">取消</el-button>
            <el-button size="small" type="primary" :loading="prBindDlg.busy" @click="submitPrBind">绑定</el-button>
          </template>
        </el-dialog>

        <el-dialog v-model="prAddDlg.visible" title="手工添加电源资源" width="520px" append-to-body>
          <el-form label-width="110px">
            <el-form-item label="节点" required>
              <el-select
                v-model="prAddDlg.node_id"
                filterable
                placeholder="选择 wirelog 节点"
                style="width:100%"
              >
                <el-option
                  v-for="n in wlNodes"
                  :key="n.node_id"
                  :label="(n.display_name || n.node_id) + ' (' + n.node_id + ')'"
                  :value="n.node_id"
                />
              </el-select>
            </el-form-item>
            <el-form-item label="设备 id" required>
              <el-input v-model="prAddDlg.power_dev" placeholder="power_dev，如 relay1" clearable />
            </el-form-item>
            <el-form-item label="名称">
              <el-input v-model="prAddDlg.name" placeholder="可选" clearable />
            </el-form-item>
            <el-form-item label="COM">
              <el-input v-model="prAddDlg.com" placeholder="可选，如 COM24" clearable />
            </el-form-item>
            <el-form-item label="通道号" required>
              <el-input v-model="prAddDlg.channel" placeholder="如 1" clearable />
            </el-form-item>
            <el-form-item label="端点" required>
              <el-input v-model="prAddDlg.endpoint" placeholder="tcp://host:port" clearable />
            </el-form-item>
            <el-form-item label="位置">
              <el-input v-model="prAddDlg.location" placeholder="可选，电源设备所在位置（≤64 字）" maxlength="64" clearable />
            </el-form-item>
            <el-form-item label="驱动/型号">
              <el-input v-model="prAddDlg.driver" placeholder="可选，relay 驱动名（≤32 字）" maxlength="32" clearable />
            </el-form-item>
          </el-form>
          <template #footer>
            <el-button @click="prAddDlg.visible = false">取消</el-button>
            <el-button type="primary" :loading="prAddDlg.busy" @click="submitPrAdd">登记</el-button>
          </template>
        </el-dialog>

        <el-dialog
          v-model="prRebootDlg.visible"
          :title="'重启测试 · ' + prRebootDlg.power_dev + ' CH' + prRebootDlg.channel"
          width="520px"
          append-to-body
          @close="stopPrRebootPoll"
        >
          <el-form label-width="90px" size="small">
            <el-form-item label="间隔">
              <el-input-number v-model="prRebootDlg.interval_s" :min="1" :max="3600" />
              <span class="comres-muted" style="margin-left:8px">秒</span>
            </el-form-item>
            <el-form-item label="次数">
              <el-input-number v-model="prRebootDlg.repeat" :min="1" :max="1000" />
              <span class="comres-muted" style="margin-left:8px">次</span>
            </el-form-item>
            <el-form-item label="预计耗时">
              <span>{{ prRebootEstimatedText }}</span>
            </el-form-item>
          </el-form>
          <div
            v-if="prRebootDlg.status"
            style="margin:8px 0;padding:8px;background:#f5f7fa;border-radius:4px;font-size:13px"
          >
            <el-tag v-if="prRebootDlg.status.running" size="small" type="warning">运行中</el-tag>
            <el-tag v-else size="small" type="info">{{ prRebootDlg.status.cancelled ? '已停止' : '已结束' }}</el-tag>
            <span style="margin-left:8px">{{ prRebootStatusText }}</span>
          </div>
          <div class="comres-muted" style="font-size:12px">
            一轮 = 断电→保持({{ prRebootDlg.hold_ms }}ms)→上电，然后等待间隔秒。
          </div>
          <template #footer>
            <el-button
              size="small"
              type="primary"
              :loading="prRebootDlg.starting"
              :disabled="prRebootDlg.status && prRebootDlg.status.running"
              @click="startPrRebootTest"
            >开始</el-button>
            <el-button
              size="small"
              :loading="prRebootDlg.stopping"
              :disabled="!(prRebootDlg.status && prRebootDlg.status.running)"
              @click="stopPrRebootTest"
            >停止</el-button>
            <el-button size="small" @click="closePrRebootDlg">关闭</el-button>
          </template>
        </el-dialog>
          </el-tab-pane>
          <el-tab-pane label="CtrlRes 设置" name="settings">
        <!-- CtrlRes 设置：组织与授权 / 数据维护 / 客户端（0.54.47 由 COMRes 子页签上提） -->
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;gap:12px;flex-wrap:wrap">
          <h2 style="margin:0">CtrlRes 设置</h2>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <el-tag
              size="small"
              :type="comresAuthPendingCount > 0 ? 'warning' : 'info'"
              style="cursor:pointer"
              @click="openComresAuthDrawer"
            >待审批 {{ comresAuthPendingCount }} 条</el-tag>
            <span v-if="comresAuthLastApprovedAt" class="comres-muted" style="font-size:12px">
              上次批准 {{ formatLocal(comresAuthLastApprovedAt) }}
            </span>
            <el-button size="small" type="primary" plain @click="openComresAuthDrawer">授权</el-button>
          </div>
        </div>
  <el-card shadow="never" class="comres-panel" style="margin-bottom:16px">
    <template #header><span>组织与授权</span></template>
    <div class="comres-settings-row">
      <div>
        <div style="font-weight:600;margin-bottom:4px">自动批准</div>
        <div class="comres-muted" style="font-size:12px">关闭后客户端申请进入待审，需人工批准（授权抽屉同步）</div>
      </div>
      <el-switch :disabled="me.temporary" :model-value="comresAutoApprove" @change="toggleComresAutoApprove" />
    </div>
    <div class="comres-settings-row" style="margin-top:16px;border-top:1px solid #ebeef5;padding-top:16px">
      <div>
        <div style="font-weight:600;margin-bottom:4px">待审批入口</div>
        <div class="comres-muted" style="font-size:12px">查看待审批的授权申请并批准 / 拒绝（与 COMRes 头部「授权」按钮相同）</div>
      </div>
      <el-button size="small" type="primary" plain @click="openComresAuthDrawer">打开授权审批</el-button>
    </div>
  </el-card>

  <el-card shadow="never" class="comres-panel" style="margin-bottom:16px">
    <template #header>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span>数据维护</span>
        <el-button size="small" @click="loadComresPruneStatus">刷新</el-button>
      </div>
    </template>
    <div class="comres-settings-row">
      <div>
        <div style="font-weight:600;margin-bottom:4px">清理无效资源</div>
        <div class="comres-muted" style="font-size:12px">后台按规则自动清理（心跳超时→离线、离线 24h→删端口绑定、注册 2h 无心跳→退役、僵尸占用回收）；此按钮=立即执行一次，先出审计预览（与资源池视图按钮相同）</div>
      </div>
      <el-button size="small" type="warning" plain :loading="comresPruneBusy"
                 @click="runComresPrune">清理无效资源</el-button>
    </div>
    <div class="comres-muted" style="font-size:12px;margin-top:8px;border-top:1px solid #ebeef5;padding-top:8px">
      {{ comresPruneLastText() }}
    </div>
  </el-card>

  <el-card shadow="never" class="comres-panel" style="margin-bottom:16px">
    <template #header>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span>客户端 · 版本策略</span>
        <el-button size="small" :loading="versionPolicyLoading" @click="loadVersionPolicy">刷新</el-button>
      </div>
    </template>
    <el-alert type="info" :closable="false" show-icon style="margin-bottom:12px"
              title="低于 min_version 的 deskserialhub 客户端会收到升级提示（不阻断注册/共享）；节点级与平台级覆盖需通过接口配置" />
    <template v-if="me.role === 'admin'">
      <div class="pkg-upload-grid" style="margin-bottom:12px">
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">min_version</div>
          <el-input v-model="versionPolicyForm.min_version" size="small" placeholder="0.4.51" />
        </div>
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">enforce（强制提示）</div>
          <el-switch v-model="versionPolicyForm.enforce" />
        </div>
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">渠道</div>
          <el-select v-model="versionPolicyForm.channel" size="small" style="width:100%">
            <el-option label="prod" value="prod" />
            <el-option label="beta" value="beta" />
          </el-select>
        </div>
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">备注 message</div>
          <el-input v-model="versionPolicyForm.message" size="small" placeholder="可选" />
        </div>
      </div>
      <div style="display:flex;gap:8px">
        <el-button size="small" type="primary" plain :loading="versionPolicyBusy" @click="saveVersionPolicy">保存</el-button>
        <el-button size="small" type="danger" plain :loading="versionPolicyBusy" @click="clearVersionPolicy">清空（不限制）</el-button>
      </div>
    </template>
    <el-alert v-else type="info" :closable="false" show-icon title="仅管理员可修改版本策略" />
  </el-card>

  <el-card shadow="never" class="comres-panel" style="margin-bottom:16px">
    <template #header>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span>客户端 · 下载</span>
        <el-button size="small" :loading="packagesLoading" @click="loadPackages">刷新</el-button>
      </div>
    </template>
    <el-alert type="info" :closable="false" show-icon style="margin-bottom:12px"
              title="下载 standalone（ELSB）安装包；解压后双击 start_gui.pyw 或 start.cmd 启动，配置 TRES 地址与 token 即可自助注册" />
    <el-alert v-if="packagesError" type="error" :closable="false" show-icon
              :title="'列表：' + packagesError" style="margin-bottom:10px" />

    <div v-if="me.role === 'admin'" class="pkg-upload-box" style="margin-bottom:16px">
      <div style="font-weight:600;margin-bottom:10px">上传安装包（仅管理员）</div>
      <div class="pkg-upload-grid">
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">文件（zip / exe / msi）</div>
          <el-upload :auto-upload="false" :show-file-list="true" :limit="1"
                     accept=".zip,.exe,.msi"
                     :on-change="onPackageFileChange"
                     :on-remove="() => { packageForm.file = null }">
            <el-button size="small">选择文件</el-button>
          </el-upload>
        </div>
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">名称</div>
          <el-input v-model="packageForm.name" size="small" />
        </div>
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">版本</div>
          <el-input v-model="packageForm.version" size="small" placeholder="0.40.0" />
        </div>
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">平台</div>
          <el-select v-model="packageForm.platform" size="small" style="width:100%">
            <el-option label="Windows" value="Windows" />
            <el-option label="Linux" value="Linux" />
          </el-select>
        </div>
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">渠道</div>
          <el-select v-model="packageForm.channel" size="small" style="width:100%">
            <el-option label="prod" value="prod" />
            <el-option label="beta" value="beta" />
          </el-select>
        </div>
        <div>
          <div class="comres-muted" style="font-size:12px;margin-bottom:4px">说明</div>
          <el-input v-model="packageForm.notes" size="small" placeholder="可选" />
        </div>
        <div class="pkg-upload-action">
          <el-button size="small" type="primary" plain :loading="packageUploadBusy" @click="uploadPackage">上传</el-button>
        </div>
      </div>
    </div>

    <el-table :data="packages" border size="small" stripe v-loading="packagesLoading">
      <el-table-column prop="name" label="名称" min-width="100" />
      <el-table-column prop="version" label="版本" width="100" />
      <el-table-column prop="platform" label="平台" width="100" />
      <el-table-column label="渠道" width="90">
        <template #default="{ row }">
          <el-tag size="small" :type="row.channel === 'prod' ? 'success' : 'warning'">{{ row.channel }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="大小" width="100">
        <template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template>
      </el-table-column>
      <el-table-column label="sha256" min-width="140">
        <template #default="{ row }">
          <el-tooltip :content="row.sha256" placement="top">
            <el-button link type="primary" size="small" @click="copySha256(row)">{{ sha12(row.sha256) }}…</el-button>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column prop="uploaded_by" label="上传人" min-width="140" show-overflow-tooltip />
      <el-table-column label="时间" min-width="170">
        <template #default="{ row }">{{ formatLocal(row.uploaded_at) }}</template>
      </el-table-column>
      <el-table-column prop="download_count" label="下载次数" width="90" />
      <el-table-column label="操作" width="160" fixed="right">
        <template #default="{ row }">
          <el-button size="small" type="primary" plain tag="a"
                     :href="packageDownloadHref(row)">下载</el-button>
          <el-button v-if="me.role === 'admin'" size="small" type="danger" plain
                     @click="deletePackage(row)">删除</el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-empty v-if="!packages.length && !packagesLoading && !packagesError"
              description="还没有安装包，管理员可在上方上传" />
  </el-card>
          </el-tab-pane>
        </el-tabs>
      </div>

      <!-- 设置：系统 + 设备类型 + 通讯录 + SMTP + 介绍 + 审计 -->
      <div v-else-if="active === 'settings'">
        <h2>设置</h2>
        <el-tabs v-model="settingsTab">
          <el-tab-pane label="系统设置" name="system">
            <el-form v-if="settings" :model="settingsForm" label-width="160px" class="settings-grid-form">
              <el-form-item label="版本">
                <span>{{ versionLabel.text }}</span>
                <span style="margin-left: 8px; color: #909399">
                  {{ versionInfo ? (versionInfo.stage || '—') + ' / 来源 ' + (versionInfo.version_source || '—') : versionLabel.title }}
                </span>
              </el-form-item>
              <el-form-item label="位置规则">
                <span>{{ settings.location_rule.format }}（{{ settings.location_rule.description }}）</span>
              </el-form-item>
              <el-form-item label="探测后端">
                <el-select v-model="settingsForm.probe_backend" style="width: 160px">
                  <el-option label="real（真实 ADB 探测）" value="real" />
                </el-select>
                <span style="margin-left: 8px; color: #909399">生产只允许 real；mock 仅开发/测试（须 allow_mock_probe）</span>
              </el-form-item>
              <el-form-item label="巡检间隔（分钟）">
                <el-input-number v-model="settingsForm.patrol_interval_minutes" :min="1" :max="1440" />
              </el-form-item>
              <el-form-item label="待检设备探测间隔（分钟）">
                <el-input-number v-model="settingsForm.pending_patrol_interval_minutes" :min="1" :max="1440" />
                <span style="margin-left: 8px; color: #909399">仅探测 pending 设备；申请无可用设备时还会立即补探一次</span>
              </el-form-item>
              <el-form-item label="巡检失败阈值（轮）">
                <el-input-number v-model="settingsForm.patrol_fail_threshold" :min="1" :max="100" />
              </el-form-item>
              <el-form-item label="单人并发上限（台）">
                <el-input-number v-model="settingsForm.holder_concurrency_limit" :min="1" :max="20" />
              </el-form-item>
              <el-form-item label="租约 TTL（分钟）">
                <el-input-number v-model="settingsForm.lease_ttl_minutes" :min="1" :max="1440" />
              </el-form-item>
              <el-form-item label="宽限期（分钟）">
                <el-input-number v-model="settingsForm.lease_grace_minutes" :min="0" :max="1440" />
              </el-form-item>
              <el-form-item label="租约上限（分钟）">
                <el-input-number v-model="settingsForm.lease_max_minutes" :min="1" :max="10080" />
              </el-form-item>
              <el-form-item label="offer 窗口（秒）">
                <el-input-number v-model="settingsForm.offer_window_seconds" :min="5" :max="3600" />
              </el-form-item>
              <el-form-item label="要求心跳">
                <el-switch v-model="settingsForm.heartbeat_required" />
              </el-form-item>
              <el-form-item label="心跳间隔（分钟）">
                <el-input-number v-model="settingsForm.heartbeat_interval_minutes" :min="1" :max="1440" />
              </el-form-item>
              <el-form-item label="心跳超时宽限（分钟）">
                <el-input-number v-model="settingsForm.heartbeat_miss_grace_minutes" :min="1" :max="1440" />
              </el-form-item>
              <el-form-item
                v-if="Number(settingsForm.lease_ttl_minutes) > Number(settingsForm.heartbeat_interval_minutes) + Number(settingsForm.heartbeat_miss_grace_minutes)"
                label=" "
              >
                <span style="color: #e6a23c; font-size: 12px">
                  当前 TTL 大于心跳宽限，未心跳的租约将在 interval+grace 分钟后被提前回收
                </span>
              </el-form-item>
              <el-form-item label="凭据有效期（天）">
                <el-input-number v-model="settingsForm.credential_valid_days" :min="1" :max="3650" />
              </el-form-item>
              <el-form-item label="allow_apply_when_suspect">
                <el-switch v-model="settingsForm.allow_apply_when_suspect" />
              </el-form-item>
              <el-form-item label="knock 总开关">
                <el-switch v-model="settingsForm.pending_auto_recover_enabled" />
              </el-form-item>
              <el-form-item label="默认敲门事件码">
                <el-input v-model="settingsForm.pending_knock_eventcode" maxlength="6" style="width: 140px" />
              </el-form-item>
              <el-form-item label="单轮等待（秒）">
                <el-input-number v-model="settingsForm.pending_knock_timeout" :min="5" :max="30" />
              </el-form-item>
              <el-form-item label="Knock 项目名单" class="settings-grid-full">
                <div style="width: 100%">
                  <p style="margin: 0 0 8px; color: #909399; font-size: 12px">
                    匹配优先级：设备类型 &gt; 工程 &gt; 通配（通配仅注册前探测生效）。
                    设备类型提交 type_code；工程按 Device.project_name 精确匹配。
                    最多 3 轮，序列内 0.5s，轮间 ≥4s，整次预算 45s。名单空时仅 PENDING 兼容降级。
                  </p>
                  <el-table :data="settingsForm.knock_projects" border size="small" style="width: 100%; margin-bottom: 8px" table-layout="auto">
                    <el-table-column label="匹配方式" min-width="130">
                      <template #default="{ row }">
                        <el-select v-model="row.match" style="width: 100%" @change="onKnockMatchChange(row)">
                          <el-option value="type" label="设备类型" />
                          <el-option value="project" label="工程" />
                          <el-option value="any" label="通配*" />
                        </el-select>
                      </template>
                    </el-table-column>
                    <el-table-column label="匹配目标" min-width="220">
                      <template #default="{ row, $index }">
                        <el-select
                          v-if="row.match === 'type'"
                          v-model="row.device_type"
                          filterable
                          placeholder="选择设备类型"
                          style="width: 100%"
                        >
                          <el-option
                            v-for="opt in knockTypeOptionsForRow($index)"
                            :key="opt.value"
                            :label="opt.label"
                            :value="opt.value"
                          />
                        </el-select>
                        <el-select
                          v-else-if="row.match === 'project'"
                          v-model="row.project_name"
                          filterable
                          :allow-create="false"
                          placeholder="选择工程"
                          style="width: 100%"
                        >
                          <el-option
                            v-for="opt in knockProjectSelectOptionsForRow($index)"
                            :key="opt.value"
                            :label="opt.label"
                            :value="opt.value"
                          />
                        </el-select>
                        <span v-else style="color: #909399; font-size: 12px">通配（仅注册前）</span>
                      </template>
                    </el-table-column>
                    <el-table-column label="eventcode" min-width="120">
                      <template #default="{ row }">
                        <el-input v-model="row.eventcode" placeholder="默认" maxlength="6" />
                      </template>
                    </el-table-column>
                    <el-table-column label="wait_timeout" min-width="130">
                      <template #default="{ row }">
                        <el-input-number v-model="row.wait_timeout" :min="5" :max="30" controls-position="right" style="width: 100%" />
                      </template>
                    </el-table-column>
                    <el-table-column label="" width="72">
                      <template #default="{ $index }">
                        <el-button link type="danger" @click="removeKnockProjectRow($index)">删</el-button>
                      </template>
                    </el-table-column>
                  </el-table>
                  <el-tooltip content="已无可用匹配项" placement="top" :disabled="!knockAddDisabled()">
                    <span style="display: inline-block">
                      <el-button size="small" :disabled="knockAddDisabled()" @click="addKnockProjectRow">添加一项</el-button>
                    </span>
                  </el-tooltip>
                </div>
              </el-form-item>
              <el-form-item class="settings-grid-full">
                <el-button type="primary" :loading="settingsSaving" @click="saveSettings">保存</el-button>
              </el-form-item>
            </el-form>
</el-tab-pane>

          <el-tab-pane label="设备类型" name="product-types">
            <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px">
              <h3 style="margin: 0">设备类型元数据（defconfig / SDK / 编译 / 镜像·升级方式 / 芯片·浮点 / 备注）</h3>
              <el-button v-if="me.role === 'admin'" type="primary" @click="openPtCreate">新增机型</el-button>
            </div>
            <p style="color: #909399">新增机型时 5 个工程字段默认必填；勾选「允许不完整（仅测试）」可放开。无引用时可物理删除（需二次确认）。</p>
            <el-table :data="enabledProductTypes" border>
              <el-table-column prop="type_code" label="type_code" width="150" />
              <el-table-column prop="display_name" label="名称" width="140" />
              <el-table-column prop="defconfig" label="defconfig" width="200" show-overflow-tooltip />
              <el-table-column label="完整度" width="110">
                <template #default="{ row }"><el-tag :type="row.complete ? 'success' : 'warning'">{{ row.complete_label }}</el-tag></template>
              </el-table-column>
              <el-table-column label="芯片 / 浮点" width="180">
                <template #default="{ row }">{{ row.chip_model || '-' }} · {{ row.float_abi || 'auto' }}{{ row.has_fpu ? ' (FPU)' : '' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="330" fixed="right">
                <template #default="{ row }">
                  <template v-if="me.role === 'admin'">
                    <el-button size="small" @click="openPtEdit(row)">编辑</el-button>
                    <el-button size="small" @click="openPtDerive(row, false)">派生</el-button>
                    <el-button size="small" type="danger" @click="disableProductType(row.type_code)">停用</el-button>
                    <el-button size="small" type="danger" plain @click="deleteProductType(row.type_code)">删除</el-button>
                  </template>
                  <span v-else style="color: #c0c4cc; font-size: 12px">仅 admin 可改</span>
                </template>
              </el-table-column>
            </el-table>
            <p v-if="!enabledProductTypes.length" style="color: #909399">暂无启用中的设备类型。</p>

            <el-collapse style="margin-top: 16px">
              <el-collapse-item :title="'已停用的类型 (' + disabledProductTypes.length + ')'" name="disabled">
                <el-table :data="disabledProductTypes" border>
                  <el-table-column prop="type_code" label="type_code" width="150" />
                  <el-table-column prop="display_name" label="名称" width="140" />
                  <el-table-column prop="defconfig" label="defconfig" width="200" show-overflow-tooltip />
                  <el-table-column label="状态" width="90">
                    <template #default><el-tag type="info">停用</el-tag></template>
                  </el-table-column>
                  <el-table-column label="操作" width="200">
                    <template #default="{ row }">
                      <template v-if="me.role === 'admin'">
                        <el-button size="small" type="success" @click="enableProductType(row.type_code)">启用</el-button>
                        <el-button size="small" type="danger" plain @click="deleteProductType(row.type_code)">删除</el-button>
                      </template>
                      <span v-else style="color: #c0c4cc; font-size: 12px">仅 admin 可改</span>
                    </template>
                  </el-table-column>
                </el-table>
                <p v-if="!disabledProductTypes.length" style="color: #909399">没有已停用的类型。</p>
              </el-collapse-item>
            </el-collapse>
          </el-tab-pane>

          <el-tab-pane label="固件基线" name="firmware-baseline">
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
              <h3 style="margin:0">XOS 基线（Daily 自动）</h3>
              <el-button
                v-if="me.role === 'admin'"
                type="primary"
                :loading="baselinesRefreshing"
                @click="refreshBaselines"
              >立即刷新</el-button>
            </div>
            <p style="color:#909399;font-size:12px;margin:0 0 8px">
              从 Daily/XOS 抓取各项目最新构建；Android / NUTTX 靠下方人工标注。无法解析时显示「无基线」，不猜测落后。
            </p>
            <el-table :data="xosBaselines" border v-loading="baselinesLoading" size="small">
              <el-table-column prop="scope_key" label="Daily 项目" width="160" />
              <el-table-column prop="baseline_tag" label="最新 tag" width="140" />
              <el-table-column prop="baseline_built_at" label="构建时间" width="160" />
              <el-table-column label="匹配 family" min-width="180">
                <template #default="{ row }">{{ (row.families || []).join(', ') || '—' }}</template>
              </el-table-column>
              <el-table-column label="设备数" width="80">
                <template #default="{ row }">{{ row.device_count }}</template>
              </el-table-column>
              <el-table-column label="来源" min-width="200" show-overflow-tooltip>
                <template #default="{ row }">
                  <a v-if="row.source_url" :href="row.source_url" target="_blank" rel="noopener">{{ row.source_url }}</a>
                  <span v-else>{{ row.source || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column v-if="me.role === 'admin'" label="操作" width="90">
                <template #default="{ row }">
                  <el-button size="small" type="danger" link @click="deleteBaseline(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
            <p v-if="!xosBaselines.length && !baselinesLoading" style="color:#909399">尚无 XOS 基线，点「立即刷新」从 Daily 拉取。</p>

            <h3 style="margin:20px 0 8px">人工标注（Android / NUTTX）</h3>
            <el-form v-if="me.role === 'admin'" inline style="margin-bottom:8px">
              <el-form-item label="机型">
                <el-select v-model="baselineManual.product_type" filterable placeholder="ProductType" style="width:180px">
                  <el-option
                    v-for="p in enabledProductTypes"
                    :key="p.type_code"
                    :label="p.type_code + ' · ' + (p.display_name || '')"
                    :value="p.type_code"
                  />
                </el-select>
              </el-form-item>
              <el-form-item label="标准版本">
                <el-input v-model="baselineManual.baseline_tag" placeholder="与 os_version / build_id / firmware_version 比对" style="width:240px" />
              </el-form-item>
              <el-form-item label="备注">
                <el-input v-model="baselineManual.note" placeholder="注明比对字段" style="width:200px" />
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="baselineManualSaving" @click="saveManualBaseline">保存</el-button>
              </el-form-item>
            </el-form>
            <el-table :data="manualBaselines" border size="small">
              <el-table-column prop="scope_key" label="机型" width="140" />
              <el-table-column prop="baseline_tag" label="标准版本" width="200" />
              <el-table-column prop="note" label="备注" min-width="160" show-overflow-tooltip />
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="设备数" width="80">
                <template #default="{ row }">{{ row.device_count }}</template>
              </el-table-column>
              <el-table-column v-if="me.role === 'admin'" label="操作" width="160">
                <template #default="{ row }">
                  <el-button v-if="row.enabled" size="small" @click="disableManualBaseline(row)">停用</el-button>
                  <el-button size="small" type="danger" link @click="deleteBaseline(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </el-tab-pane>

          <el-tab-pane v-if="me.role === 'admin'" label="人员通讯录" name="contacts">
            <h3>人员通讯录</h3>
            <el-table :data="contacts" border>
              <el-table-column prop="email" label="邮箱" width="240" />
              <el-table-column prop="name" label="姓名" width="160" />
              <el-table-column prop="note" label="备注" />
              <el-table-column label="创建时间" width="200"><template #default="{ row }">{{ formatLocal(row.created_at) }}</template></el-table-column>
              <el-table-column label="操作" width="150">
                <template #default="{ row }">
                  <el-button size="small" @click="openEdit(row)">编辑</el-button>
                  <el-button size="small" type="danger" @click="deleteContact(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
            <h3>新增联系人</h3>
            <el-form inline>
              <el-form-item label="邮箱"><el-input v-model="contactForm.email" placeholder="name@quaming.com" /></el-form-item>
              <el-form-item label="姓名"><el-input v-model="contactForm.name" /></el-form-item>
              <el-form-item label="备注"><el-input v-model="contactForm.note" /></el-form-item>
              <el-form-item><el-button type="primary" @click="addContact">新增</el-button></el-form-item>
            </el-form>
          </el-tab-pane>

          <el-tab-pane v-if="me.role === 'admin'" label="SMTP 配置" name="smtp">
            <h3>SMTP 配置</h3>
            <el-form v-if="smtp" label-width="100px" style="max-width: 560px">
              <el-form-item label="server"><el-input v-model="smtp.server" /></el-form-item>
              <el-form-item label="port"><el-input-number v-model="smtp.port" :min="1" :max="65535" /></el-form-item>
              <el-form-item label="user"><el-input v-model="smtp.user" /></el-form-item>
              <el-form-item label="password"><el-input v-model="smtp.password" type="password" show-password /></el-form-item>
              <el-form-item label="use_ssl"><el-switch v-model="smtp.use_ssl" active-value="true" inactive-value="false" /></el-form-item>
              <el-form-item label="from"><el-input v-model="smtp.from" /></el-form-item>
              <el-form-item><el-button type="primary" @click="saveSmtp">保存配置</el-button></el-form-item>
            </el-form>
            <h3>发测试邮件</h3>
            <el-form inline>
              <el-form-item label="收件人"><el-input v-model="smtpTestTo" placeholder="name@quaming.com" style="width: 260px" /></el-form-item>
              <el-form-item><el-button @click="testSmtp">发测试邮件</el-button></el-form-item>
            </el-form>
          </el-tab-pane>
          <el-tab-pane v-if="me.role === 'admin'" label="审计" name="audit">
            <div style="margin-bottom: 12px">
              <el-select v-model="auditAction" placeholder="按动作筛选（全部）" clearable @change="filterAudit" style="width: 240px">
                <el-option v-for="a in (audit ? audit.actions : [])" :key="a" :label="a" :value="a" />
              </el-select>
            </div>
            <el-table :data="audit ? audit.events : []" border>
              <el-table-column label="时间" width="200"><template #default="{ row }">{{ formatLocal(row.created_at) }}</template></el-table-column>
              <el-table-column prop="actor" label="主体" width="180" />
              <el-table-column prop="action" label="动作" width="160" />
              <el-table-column prop="object" label="对象" width="150" />
              <el-table-column label="详情"><template #default="{ row }">{{ row.detail ? JSON.stringify(row.detail) : '-' }}</template></el-table-column>
            </el-table>
          </el-tab-pane>

          <el-tab-pane v-if="me.role === 'admin'" label="反馈与建议" name="feedback">
            <div style="margin-bottom: 12px">
              <el-button type="primary" tag="a" :href="feedbackUrl" target="_blank" rel="noopener" style="margin-right:12px;text-decoration:none">提交反馈 ↗</el-button>
              <el-button @click="loadFeedback" style="margin-right:12px">刷新</el-button>
              <el-select v-model="feedbackStatus" placeholder="按状态筛选（全部）" clearable @change="loadFeedback" style="width: 220px">
                <el-option label="待处理" value="pending" />
                <el-option label="已采纳" value="accepted" />
                <el-option label="暂缓" value="deferred" />
                <el-option label="已驳回" value="rejected" />
              </el-select>
            </div>
            <el-table :data="feedbackList" border>
              <el-table-column label="时间" width="170"><template #default="{ row }">{{ formatLocal(row.created_at) }}</template></el-table-column>
              <el-table-column label="类别" width="100">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.category === 'bug' ? 'danger' : (row.category === 'praise' ? 'success' : 'info')">{{ feedbackTypes[row.category] || row.category }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="agent_label" label="来源 / 提交人" width="180">
                <template #default="{ row }">{{ row.agent_label || '-' }}</template>
              </el-table-column>
              <el-table-column label="反馈内容 / 评审备注" min-width="240">
                <template #default="{ row }">
                  <div class="feedback-summary">{{ row.content }}</div>
                  <el-button link type="primary" @click="viewFeedback(row)">{{ row.has_evidence ? '查看详情与附件' : '查看详情' }}</el-button>
                  <small style="color:#687789">{{ row.feedback_id }}</small>
                  <div v-if="row.admin_note" style="color: #909399; font-size: 12px; margin-top: 4px">评审：{{ row.admin_note }}</div>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag v-if="row.status === 'pending'" size="small" type="warning">待处理</el-tag>
                  <el-tag v-else-if="row.status === 'accepted'" size="small" type="success">已采纳</el-tag>
                  <el-tag v-else-if="row.status === 'deferred'" size="small" type="info">暂缓</el-tag>
                  <el-tag v-else size="small" type="danger">已驳回</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="240">
                <template #default="{ row }">
                  <el-button size="small" link type="success" @click="reviewFeedback(row, 'accepted')">采纳</el-button>
                  <el-button size="small" link type="info" @click="reviewFeedback(row, 'deferred')">暂缓</el-button>
                  <el-button size="small" link type="danger" @click="reviewFeedback(row, 'rejected')">驳回</el-button>
                  <el-button size="small" link type="danger" @click="deleteFeedback(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
            <el-drawer :model-value="!!feedbackDetail" title="反馈详情" size="min(680px, 96vw)" @close="feedbackDetail = null">
              <template v-if="feedbackDetail">
                <el-tag>{{ feedbackTypes[feedbackDetail.category] }}</el-tag>
                {{ feedbackDetail.agent_label }} · {{ formatLocal(feedbackDetail.created_at) }}
                <p>{{ feedbackDetail.feedback_id }}</p>
                <h3>问题描述</h3>
                <p style="white-space:pre-wrap">{{ feedbackDetail.content }}</p>
                <template v-if="feedbackDetail.images?.length">
                  <h3>截图</h3>
                  <el-image v-for="(img,i) in feedbackDetail.images" :key="i" :src="img" fit="contain"
                    style="width:46%;height:155px;margin:1%;background:#f5f7fa;border-radius:8px"
                    :preview-src-list="feedbackDetail.images" :initial-index="i" preview-teleported />
                </template>
                <template v-if="feedbackDetail.logs">
                  <h3>相关日志</h3>
                  <pre style="white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f6fa;padding:14px;border-radius:8px">{{ feedbackDetail.logs }}</pre>
                </template>
                <p v-if="feedbackDetail.admin_note">评审备注：{{ feedbackDetail.admin_note }}</p>
              </template>
            </el-drawer>
          </el-tab-pane>

          <!-- v0.24 截图存储管理：概况 + 保留策略 + 立即清理 -->
          <el-tab-pane v-if="me.role === 'admin'" label="截图存储" name="screenshots">
            <h3 style="margin-top: 0">截图存储概况</h3>
            <el-descriptions :column="3" border size="small" style="max-width: 700px; margin-bottom: 14px">
              <el-descriptions-item label="截图总数">{{ screenshotStats ? screenshotStats.count : '-' }} 张</el-descriptions-item>
              <el-descriptions-item label="占用空间">{{ humanBytes(screenshotStats ? screenshotStats.total_bytes : null) }}</el-descriptions-item>
              <el-descriptions-item label="涉及设备">{{ screenshotStats ? screenshotStats.devices : '-' }} 台</el-descriptions-item>
            </el-descriptions>
            <div style="margin-bottom: 16px">
              <el-button @click="loadScreenshotStats">刷新统计</el-button>
              <el-button type="warning" :loading="screenshotStatsLoading" @click="runScreenshotPrune">立即清理</el-button>
              <span style="margin-left: 10px; color: #909399; font-size: 12px">按保留天数与总数上限删除最旧截图，删除写入审计（screenshot_prune）</span>
            </div>
            <h3>保留策略</h3>
            <el-form v-if="settings" :model="settingsForm" label-width="220px" style="max-width: 640px">
              <el-form-item label="每台设备最多保留（张）">
                <el-input-number v-model="settingsForm.screenshot_max_per_device" :min="1" :max="1000" />
              </el-form-item>
              <el-form-item label="全局保留天数（天）">
                <el-input-number v-model="settingsForm.screenshot_retention_days" :min="1" :max="3650" />
              </el-form-item>
              <el-form-item label="全局最多保留（张）">
                <el-input-number v-model="settingsForm.screenshot_total_max" :min="1" :max="100000" />
              </el-form-item>
              <el-form-item label="释放/换用户时清空该设备截图">
                <el-switch v-model="settingsForm.screenshot_cleanup_on_release" />
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="settingsSaving" @click="saveSettings">保存策略</el-button>
              </el-form-item>
            </el-form>
          </el-tab-pane>
          <el-tab-pane label="编译服务器" name="build-servers">
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
              <h3 style="margin:0">我的编译服务器（账号私有，SSH 凭据加密保管，服务端集中执行，不下发 agent）</h3>
              <el-button v-if="!myBuildRow" type="primary" @click="openBsCreate">添加我的编译服务器</el-button>
            </div>
            <p style="color:#909399">只显示当前登录账号自己的编译服务器（token 隔离，管理员也不互看）。每个账号一账号一台。点「探测」：端口→认证→工作目录→git→工具链，全通过才具备 SDK 编译升级能力。密钥模式留空会自动生成 ed25519，公钥需放到编译机。</p>
            <el-table :data="buildServers" border>
              <el-table-column prop="name" label="名称" width="140" />
              <el-table-column label="主机" width="180">
                <template #default="{ row }">{{ row.username }}@{{ row.host }}:{{ row.port }}</template>
              </el-table-column>
              <el-table-column label="认证" width="110">
                <template #default="{ row }"><el-tag size="small">{{ row.auth_mode === 'key' ? '密钥' : row.auth_mode === 'agent' ? '免密' : '密码' }}</el-tag><span v-if="row.secret_mask" style="margin-left:6px;color:#909399">{{ row.secret_mask }}</span></template>
              </el-table-column>
              <el-table-column label="状态" width="110">
                <template #default="{ row }"><el-tag :type="bsTagType(row.status)" size="small">{{ row.status }}</el-tag></template>
              </el-table-column>
              <el-table-column label="探测详情" show-overflow-tooltip>
                <template #default="{ row }">
                  <span v-if="row.probe_detail">
                    <el-tag v-for="st in row.probe_detail.steps" :key="st.step" :type="st.ok ? 'success' : 'danger'" size="small" style="margin-right:4px">{{ st.step }}</el-tag>
                  </span>
                  <span v-else style="color:#c0c4cc">尚未探测</span>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="280">
                <template #default="{ row }">
                  <el-button size="small" :loading="bsProbing === row.server_id" @click="probeBs(row)">探测</el-button>
                  <el-button v-if="row.public_key" size="small" @click="showBsPub(row)">公钥</el-button>
                  <el-button size="small" @click="openBsEdit(row)">编辑</el-button>
                  <el-button size="small" type="danger" plain @click="deleteBs(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </el-tab-pane>
          <el-tab-pane label="系统介绍" name="intro">
            <div class="intro-toolbar">
              <a class="intro-open" href="intro.html" target="_blank" rel="noopener">在全页面打开系统介绍 ↗</a>
            </div>
            <iframe src="intro.html" title="系统介绍"
              style="width:100%;height:74vh;border:1px solid var(--el-border-color);border-radius:10px;"></iframe>
          </el-tab-pane>
        </el-tabs>

        <el-dialog v-model="editDialog" title="编辑联系人" width="440px">
          <el-form label-width="70px">
            <el-form-item label="邮箱"><el-input v-model="editRow.email" disabled /></el-form-item>
            <el-form-item label="姓名"><el-input v-model="editRow.name" /></el-form-item>
            <el-form-item label="备注"><el-input v-model="editRow.note" /></el-form-item>
          </el-form>
          <template #footer><el-button @click="editDialog = false">取消</el-button><el-button type="primary" @click="saveEdit">保存</el-button></template>
        </el-dialog>

        <el-dialog v-model="ptEditDialog" :title="'编辑设备类型 · ' + ptEditRow.type_code" width="820px" :close-on-click-modal="false">
          <el-form label-width="96px" class="pt-grid">
            <el-form-item label="type_code">
              <el-input v-model="ptEditRow.new_type_code" placeholder="机型主键，可直接修改（会同步已有设备的机型）" />
            </el-form-item>
            <el-form-item label="名称">
              <el-input v-model="ptEditRow.display_name" placeholder="展示名（给人看），留空则用 type_code" />
              <div class="form-hint">该名称会作为新建设备的默认名称，建议使用人类可读名称，不要与 type_code 相同。</div>
            </el-form-item>
            <el-form-item label="defconfig"><el-input v-model="ptEditRow.defconfig" placeholder="project_moto_ld_defconfig" /></el-form-item>
            <el-form-item label="主芯片型号"><el-input v-model="ptEditRow.chip_model" placeholder="如 Cortex-A7（探测可自动回填）" /></el-form-item>
            <el-form-item label="有屏"><el-switch v-model="ptEditRow.has_screen" /></el-form-item>
            <el-form-item label="有灯"><el-switch v-model="ptEditRow.has_led" /></el-form-item>
            <el-form-item label="串口数"><el-input-number v-model="ptEditRow.serial_count" :min="0" /></el-form-item>
            <el-form-item label="ADB 端口"><el-input-number v-model="ptEditRow.adb_port" :min="1" :max="65535" /></el-form-item>
            <el-form-item label="机型匹配正则"><el-input v-model="ptEditRow.model_pattern" placeholder="留空则不按型号自动归档" /></el-form-item>
            <el-form-item label="编译服务器">
              <el-select v-model="ptEditRow.build_server_id" clearable placeholder="不绑定" style="width: 100%">
                <el-option v-for="b in buildServers" :key="b.server_id" :label="b.name + '（' + b.host + '）'" :value="b.server_id" />
              </el-select>
            </el-form-item>
            <el-form-item label="SDK 获取命令" class="pt-full"><el-input v-model="ptEditRow.sdk_repo_cmd" type="textarea" :rows="2" placeholder="repo init -u http://.../manifest; repo sync -j8" /></el-form-item>
            <el-form-item label="编译命令" class="pt-full"><el-input v-model="ptEditRow.build_cmd" type="textarea" :rows="2" placeholder="make distclean && make xxx_defconfig && make xos -j8" /></el-form-item>
            <el-form-item label="镜像路径">
              <el-input v-model="ptEditRow.image_path" :placeholder="ptEditRow.flash_method === 'image' ? '编译机上的镜像 script.ini 路径或 qmimages 目录' : 'out/qm10xd_linux/qmimages/'" />
              <div v-if="ptEditRow.flash_method === 'image'" class="form-hint">镜像升级：填写编译机上的 script.ini 路径或 qmimages 目录。</div>
            </el-form-item>
            <el-form-item label="升级方式">
              <el-select v-model="ptEditRow.flash_method" style="width: 100%">
                <el-option label="DB 升级（默认）" value="db" />
                <el-option label="镜像升级" value="image" />
                <el-option label="不支持远程升级" value="unsupported" />
              </el-select>
              <div class="form-hint">决定刷机入口默认走 DB / 镜像，或直接拒绝远程升级。</div>
            </el-form-item>
            <el-form-item v-if="ptEditRow.flash_method === 'db'" label="DB 路径" class="pt-full">
              <div style="display:flex; gap:8px; width:100%">
                <el-input v-model="ptEditRow.db_project_name" placeholder="工程名 / 相对路径 / http(s) URL / 局域网地址如 \\host\path" style="flex:1" />
                <el-button :loading="ptEditRow.db_probing" @click="probeDbFeatures(ptEditRow)">探测特征</el-button>
              </div>
              <div v-if="ptEditRow.db_features && ptEditRow.db_features.length" style="margin-top:8px">
                <div class="form-hint" style="margin-bottom:4px">候选特征（AND 过滤版本目录名）：</div>
                <el-checkbox-group v-model="ptEditRow.feature_filter">
                  <el-checkbox v-for="f in ptEditRow.db_features" :key="f.name" :label="f.name">
                    {{ f.name }}（{{ f.count }} 个目录）
                  </el-checkbox>
                </el-checkbox-group>
              </div>
            </el-form-item>
            <el-alert v-if="ptEditRow.flash_method === 'unsupported'" type="warning" :closable="false" show-icon style="margin-bottom:10px"
              title="该机型已标记为不支持远程升级，刷机入口将返回 FLASH_UNSUPPORTED" />
            <el-form-item label="浮点 ABI">
              <el-select v-model="ptEditRow.float_abi" style="width: 100%">
                <el-option label="auto（探测自动判定）" value="auto" />
                <el-option label="hard（硬浮点 / vxosdbg）" value="hard" />
                <el-option label="soft（软浮点 / xosdbg）" value="soft" />
              </el-select>
            </el-form-item>
            <el-form-item label="硬件 FPU"><el-switch v-model="ptEditRow.has_fpu" /></el-form-item>
            <el-form-item label="备注" class="pt-full"><el-input v-model="ptEditRow.notes" type="textarea" :rows="2" placeholder="其他备注" /></el-form-item>
          </el-form>
          <template #footer><el-button @click="ptEditDialog = false">取消</el-button><el-button type="primary" @click="savePtEdit">保存</el-button></template>
        </el-dialog>

        

        <el-dialog v-model="bsDialog" :title="bsRow.server_id ? '编辑编译服务器' : '添加编译服务器'" width="560px" :close-on-click-modal="false">
          <el-form label-width="110px">
            <el-form-item label="名称"><el-input v-model="bsRow.name" placeholder="如 build01" /></el-form-item>
            <el-form-item label="主机"><el-input v-model="bsRow.host" placeholder="IP 或域名" /></el-form-item>
            <el-form-item label="端口"><el-input-number v-model="bsRow.port" :min="1" :max="65535" /></el-form-item>
            <el-form-item label="用户名"><el-input v-model="bsRow.username" /></el-form-item>
            <el-form-item label="认证方式">
              <el-radio-group v-model="bsRow.auth_mode">
                <el-radio value="password">密码（默认）</el-radio>
                <el-radio value="key">密钥（推荐）</el-radio>
                <el-radio value="agent">免密（本机已配置）</el-radio>
              </el-radio-group>
            </el-form-item>
            <el-form-item v-if="bsRow.auth_mode === 'agent'" label=" ">
              <span style="color:#909399;font-size:12px;line-height:1.5">复用运行 TRES 服务的本机已配置免密（~/.ssh 默认密钥 / agent / config），无需填写或保存任何凭据。</span>
            </el-form-item>
            <el-form-item v-if="bsRow.auth_mode !== 'agent'" :label="bsRow.auth_mode === 'key' ? '私钥/留空生成' : '密码'">
              <el-input v-model="bsRow.secret" type="textarea" :rows="3" :placeholder="bsRow.auth_mode === 'key' ? '粘贴现有 OpenSSH 私钥；留空则自动生成 ed25519' : 'SSH 登录密码，加密保管'" show-password />
            </el-form-item>
            <el-form-item label="工作根目录"><el-input v-model="bsRow.work_root" placeholder="home 下目录，默认 tres-auto" /></el-form-item>
          </el-form>
          <template #footer><el-button @click="bsDialog = false">取消</el-button><el-button type="primary" :loading="bsSaving" @click="saveBs">保存</el-button></template>
        </el-dialog>

        <el-dialog v-model="bsPubDialog" title="SSH 公钥（放到编译机 authorized_keys）" width="620px">
          <el-input v-model="bsPubKey" type="textarea" :rows="6" readonly />
          <template #footer><el-button type="primary" @click="bsPubDialog = false">知道了</el-button></template>
        </el-dialog>
      </div>

      <!-- 全局弹窗：手工添加设备（两步：探测 -> 注册） -->
      <el-dialog v-model="deviceAddVisible" title="添加设备" width="920px" :close-on-click-modal="false">
        <el-steps :active="deviceAddStep - 1" align-center finish-status="success" style="margin-bottom: 16px">
          <el-step title="探测设备" />
          <el-step title="确认信息" />
        </el-steps>

        <template v-if="deviceAddStep === 1">
          <el-radio-group v-model="deviceAddMode" style="margin-bottom: 14px"
                          @change="onDeviceAddModeChange">
            <el-radio-button value="ip">IP 直连</el-radio-button>
            <el-radio-button value="discover">设备发现</el-radio-button>
            <el-radio-button value="serial">串口（UART）</el-radio-button>
          </el-radio-group>

          <el-form v-if="deviceAddMode === 'ip'" label-width="100px">
            <el-form-item label="设备 IP" required>
              <el-input v-model="deviceAddForm.ip" placeholder="如 172.16.60.16" />
            </el-form-item>
            <el-form-item label="ADB 端口">
              <el-input-number v-model="deviceAddForm.port" :min="1" :max="65535" />
            </el-form-item>
            <el-form-item label="机型提示">
              <el-select v-model="deviceAddForm.hint_model" placeholder="可选，留空以探测为准" clearable style="width: 100%">
                <el-option v-for="t in productTypes" :key="t.type_code" :label="t.type_code" :value="t.type_code" />
              </el-select>
            </el-form-item>
          </el-form>

          <div v-else-if="deviceAddMode === 'discover'">
            <div style="display: flex; gap: 8px; margin-bottom: 10px">
              <el-input
                v-model="discoveryNetworks"
                placeholder="网段，逗号分隔，如 172.16.60.0/24；留空自动探测本机网段"
              />
              <el-button type="primary" :loading="discovering" @click="runDiscovery">扫描</el-button>
            </div>
            <el-table :data="discoveryResults" border size="small" max-height="320">
              <el-table-column prop="ip" label="IP" width="140" />
              <el-table-column label="机型" width="130">
                <template #default="{ row }">{{ row.probe?.model || '-' }}</template>
              </el-table-column>
              <el-table-column label="MAC" width="150">
                <template #default="{ row }">{{ row.mac || row.probe?.mac || '-' }}</template>
              </el-table-column>
              <el-table-column label="其他信息" width="100">
                <template #default="{ row }">
                  <el-popover placement="left" :width="260" trigger="click">
                    <template #reference>
                      <el-button size="small" link type="primary">查看详情</el-button>
                    </template>
                    <div v-if="row.error" style="color: #f56c6c; margin-bottom: 6px">探测异常：{{ row.error }}</div>
                    <el-descriptions v-if="row.other_info" :column="1" size="small" border>
                      <el-descriptions-item label="健康等级">{{ row.other_info.level || '-' }}</el-descriptions-item>
                      <el-descriptions-item label="产品名">{{ row.other_info.product_name || '-' }}</el-descriptions-item>
                      <el-descriptions-item label="固件版本">{{ row.other_info.firmware || '-' }}</el-descriptions-item>
                      <el-descriptions-item label="有线MAC">{{ row.other_info.eth_mac || '-' }}</el-descriptions-item>
                      <el-descriptions-item label="无线MAC">{{ row.other_info.wlan_mac || '-' }}</el-descriptions-item>
                      <el-descriptions-item label="存储类型">{{ row.other_info.storage || '-' }}</el-descriptions-item>
                      <el-descriptions-item label="带WiFi">{{ row.other_info.has_wifi ? '是' : '否' }}</el-descriptions-item>
                      <el-descriptions-item label="板级兼容">{{ row.other_info.board || '-' }}</el-descriptions-item>
                    </el-descriptions>
                    <div v-else>暂无更多探测信息</div>
                  </el-popover>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag v-if="row.already_registered" size="small" type="info">已登记</el-tag>
                  <el-tag v-else size="small" type="success">新设备</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="90">
                <template #default="{ row }">
                  <el-button size="small" link type="primary" @click="pickDiscovered(row)">选择</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>

          <div v-else>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
              <span class="form-hint" style="margin:0">L3 = 节点在线、串口实测可达且已取到 MAC/SN/IP；L2/L0 请先点「探测」，达到 L3 才允许添加。</span>
              <el-button size="small" :loading="serialAddLoading" @click="loadSerialAddResources">刷新</el-button>
            </div>
            <el-table :data="serialAddResources" border size="small" max-height="320"
                      v-loading="serialAddLoading" style="width:100%"
                      :row-class-name="({ row }) => row.bound_device_id || serialTarget(row) ? 'serial-row-bound' : ''"
                      :row-style="{ cursor: 'pointer' }" @row-click="onSerialRowClick">
              <el-table-column label="日志机/路" min-width="150">
                <template #default="{ row }">
                  {{ row.node_name || row.node_id }} · 路{{ row.slot }}
                  <el-tag v-if="row.node_status !== 'online'" size="small" type="info">{{ row.node_status }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="TCP COM / 接入" min-width="190">
                <template #default="{ row }">
                  <div>{{ row.com_name || row.tty_name || ('COM' + row.slot) }}</div>
                  <div class="wl-endpoint">{{ row.endpoint || '—' }}</div>
                </template>
              </el-table-column>
              <el-table-column label="指纹身份" min-width="220">
                <template #default="{ row }">
                  <div>MAC {{ serialIdentity(row).mac || '—' }}</div>
                  <div>SN {{ serialIdentity(row).sn || '—' }}</div>
                  <div>IP {{ serialIdentity(row).ip || '—' }} · {{ serialIdentity(row).model || '未识别' }}</div>
                </template>
              </el-table-column>
              <el-table-column label="等级" width="100">
                <template #default="{ row }">
                  <el-tag size="small" :type="serialLevel(row) === 'L3' ? 'success' : (serialLevel(row) === 'L2' ? 'warning' : 'info')">
                    {{ serialLevel(row) === 'L2' ? 'L2·无指纹' : serialLevel(row) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="备注" min-width="160">
                <template #default="{ row }">
                  <template v-if="row.bound_device_id">
                    <div>{{ serialBoundRemark(row) }}</div>
                  </template>
                  <div v-if="serialTarget(row)">{{ serialTarget(row) }}</div>
                  <div v-else-if="virtualUnknown">虚拟绑定待核实</div>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="200">
                <template #default="{ row }">
                  <el-button v-if="row.bound_device_id" size="small" link type="primary"
                             @click.stop="jumpToDevice(row.bound_device_id)">查看设备</el-button>
                  <el-button v-if="row.bound_device_id" size="small" link type="danger"
                             @click.stop="unbindSerialSlot(row)">解绑</el-button>
                  <span v-else-if="serialTarget(row)">虚拟设备中管理</span>
                  <template v-else-if="!virtualUnknown">
                    <el-button size="small" link type="primary"
                               :loading="serialProbingKey === (row.node_id + ':' + row.slot)"
                               :disabled="!!serialProbingKey"
                               @click.stop="probeSerialResource(row)">探测</el-button>
                    <el-button size="small" link type="primary"
                               :disabled="!serialQualified(row)"
                               @click.stop="pickSerialResource(row)">选择</el-button>
                  </template>
                </template>
              </el-table-column>
            </el-table>
            <el-empty v-if="!serialAddResources.length && !serialAddLoading"
                      description="没有未绑定的串口资源（先在 COMRes 里确认节点在线、端口已纳管）" />
          </div>
        </template>

        <template v-else>
          <el-descriptions v-if="deviceAddProbe" :column="2" border size="small" style="margin-bottom: 12px">
            <el-descriptions-item label="健康等级">{{ deviceAddProbe.probe?.level }}</el-descriptions-item>
            <el-descriptions-item label="MAC">{{ deviceAddProbe.probe?.mac || '-' }}</el-descriptions-item>
            <el-descriptions-item label="SN">{{ deviceAddProbe.probe?.sn || '-' }}</el-descriptions-item>
            <el-descriptions-item label="探测机型">{{ deviceAddProbe.probe?.model || '-' }}</el-descriptions-item>
            <el-descriptions-item v-if="deviceAddProbe.serial" label="串口">
              {{ deviceAddProbe.probe.node }} · 路{{ deviceAddProbe.probe.slot }}
              · {{ deviceAddProbe.probe.com || '—' }}
              <el-tag size="small" :type="deviceAddProbe.probe.reachable ? 'success' : 'info'" style="margin-left:6px">
                {{ deviceAddProbe.probe.reachable ? '可达' : '不可达' }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item v-if="deviceAddProbe.serial" label="接入地址">
              <span class="wl-endpoint">{{ deviceAddProbe.probe.endpoint || '—' }}</span>
            </el-descriptions-item>
          </el-descriptions>
          <el-alert
            v-if="deviceAddProbe?.identity_match?.result === 'existing'"
            type="warning" :closable="false" style="margin-bottom: 12px"
            :title="'识别为已有设备 ' + deviceAddProbe.identity_match.matched_device_id + '，注册将更新其信息而非新建'"
          />
          <el-form label-width="100px">
            <el-form-item label="位置" required>
              <el-input v-model="deviceAddConfirm.position_code" placeholder="物理位置，如 302-R2-05（同一位置可放多台设备）" />
              <div class="form-hint">同一位置可放多台设备；填自己的名字也行，不会自动加序号。「个人独享」只决定谁能申请，不影响位置。</div>
            </el-form-item>
            <el-form-item label="负责人" required>
              <el-input v-model="deviceAddConfirm.owner" placeholder="维护责任人" />
            </el-form-item>
            <el-form-item label="机型">
              <el-alert
                v-if="!deviceAddConfirm.model_class"
                type="warning" :closable="false" show-icon style="margin-bottom: 8px"
                :title="deviceAddProbe?.probe?.model
                  ? ('探测到机型 ' + deviceAddProbe.probe.model + ' 未注册，请先新增/派生，或从下拉改选已有机型')
                  : '未自动探测到设备类型，请从已注册机型中选择'"
              />
              <el-select v-model="deviceAddConfirm.model_class" placeholder="选择已注册机型" clearable style="width: 100%">
                <el-option v-for="t in enabledProductTypes" :key="t.type_code" :label="t.type_code" :value="t.type_code" />
              </el-select>
            </el-form-item>
            <el-form-item label="共享方式">
              <el-radio-group v-model="deviceAddConfirm.share_scope">
                <el-radio value="shared">公共（任何人可申请）</el-radio>
                <el-radio value="private">个人独享（仅自己）</el-radio>
                <el-radio value="restricted">指定名单</el-radio>
              </el-radio-group>
            </el-form-item>
            <template v-if="deviceAddConfirm.share_scope === 'restricted'">
              <el-form-item label="允许用户">
                <el-select v-model="deviceAddConfirm.allowed_emails" multiple filterable allow-create
                  default-first-option placeholder="选择或输入邮箱，回车添加" style="width: 100%">
                  <el-option v-for="c in contacts" :key="c.email" :label="c.email" :value="c.email" />
                </el-select>
              </el-form-item>
              <el-form-item label="允许 Agent">
                <el-select v-model="deviceAddConfirm.allowed_agent_labels" multiple filterable allow-create
                  default-first-option
                  :placeholder="deviceAddAgentOptions.length ? '按所选用户的有效凭据勾选，或手动输入' : '所选用户暂无有效凭据，可手动输入 Agent 名'"
                  style="width: 100%">
                  <el-option v-for="a in deviceAddAgentOptions" :key="a" :label="a" :value="a" />
                </el-select>
                <div class="form-hint">根据所选用户的有效 token 自动列出；只有一个 Agent 时已自动填入。</div>
              </el-form-item>
            </template>
            <el-form-item label="名称（可选）">
              <el-input v-model="deviceAddConfirm.display_name" maxlength="128" placeholder="留空自动使用设备类型名称" />
              <div class="form-hint">
                {{ deviceAddDefaultName ? ('留空时默认名称：' + deviceAddDefaultName) : '留空且所选机型无可读名称时，将使用 机型-位置 作为默认名。' }}
              </div>
            </el-form-item>
          </el-form>
        </template>

        <template #footer>
          <el-button @click="deviceAddVisible = false">取消</el-button>
          <el-button v-if="deviceAddStep === 2" @click="deviceAddStep = 1">上一步</el-button>
          <el-button v-if="deviceAddStep === 1 && deviceAddMode === 'ip'" type="primary" :loading="deviceAddProbing" @click="submitDeviceProbe">探测</el-button>
          <el-button v-else-if="deviceAddStep === 2 && deviceAddMode === 'serial'" type="primary" :loading="deviceAddSaving" @click="submitSerialDevice">从串口创建</el-button>
          <el-button v-else-if="deviceAddStep === 2" type="primary" :loading="deviceAddSaving" @click="submitDeviceRegister">确认注册</el-button>
        </template>
      </el-dialog>

      <!-- v0.26 设备编辑 -->
      <el-dialog v-model="deviceEditVisible" title="编辑设备" width="720px" :close-on-click-modal="false">
        <el-form v-if="deviceEditRow" label-width="110px" class="settings-grid-form">
          <el-form-item label="上次探测" class="settings-grid-full">
            <span style="color: #606266">
              {{ deviceEditRow.last_probe_at ? formatLocal(deviceEditRow.last_probe_at) : '从未' }}
              <span v-if="deviceProbeSource(deviceEditRow)" style="color: #909399; margin-left: 6px">
                （来源：{{ deviceProbeSource(deviceEditRow) }}）
              </span>
            </span>
          </el-form-item>
          <el-form-item label="名称"><el-input v-model="deviceEditRow.display_name" /></el-form-item>
          <el-form-item label="责任人"><el-input v-model="deviceEditRow.owner" /></el-form-item>
          <el-form-item label="位置">
            <el-input v-model="deviceEditRow.position_code" />
            <div class="form-hint">同一位置可放多台设备。</div>
          </el-form-item>
          <el-form-item v-if="me.role === 'admin'" label="机型">
            <el-select v-model="deviceEditRow.model_class" clearable style="width: 100%">
              <el-option v-for="t in enabledProductTypes" :key="t.type_code" :label="t.type_code" :value="t.type_code" />
            </el-select>
          </el-form-item>
          <el-form-item label="IP">
            <el-input v-model="deviceEditRow.ip" />
            <div class="form-hint">串口接入设备可后补 ADB IP：ADB 通了优先走 ADB，不通仍按串口判活。</div>
          </el-form-item>
          <el-form-item label="ADB 端口"><el-input-number v-model="deviceEditRow.adb_port" :min="1" :max="65535" /></el-form-item>
          <el-form-item v-if="me.role === 'admin'" label="MAC"><el-input v-model="deviceEditRow.mac" /></el-form-item>
          <template v-if="canManageDevicePolicy(deviceEditRow)">
          <el-form-item label="锁定设备" class="settings-grid-full">
            <el-switch v-model="deviceEditRow.locked" />
            <span style="margin-left: 8px; color: #909399">锁定后不参与任何分配（不影响已在用的租约）</span>
          </el-form-item>
          <el-form-item v-if="deviceEditRow.locked" label="锁定原因" class="settings-grid-full">
            <el-input v-model="deviceEditRow.locked_reason" placeholder="如 送修中 / 借出 / 不稳需要人工检查" maxlength="128" />
          </el-form-item>
          <el-form-item label="共享方式" class="settings-grid-full">
            <el-radio-group v-model="deviceEditRow.share_scope">
              <el-radio value="shared">公共（任何人可申请）</el-radio>
              <el-radio value="private">个人独享（仅自己）</el-radio>
              <el-radio value="restricted">指定名单</el-radio>
            </el-radio-group>
          </el-form-item>
          <template v-if="deviceEditRow.share_scope === 'restricted'">
            <el-form-item label="允许用户" class="settings-grid-full">
              <el-select v-model="deviceEditRow.allowed_emails" multiple filterable allow-create
                default-first-option placeholder="选择或输入邮箱，回车添加" style="width: 100%">
                <el-option v-for="c in contacts" :key="c.email" :label="c.email" :value="c.email" />
              </el-select>
            </el-form-item>
            <el-form-item label="允许 Agent" class="settings-grid-full">
              <el-select v-model="deviceEditRow.allowed_agent_labels" multiple filterable allow-create
                default-first-option
                :placeholder="deviceEditAgentOptions.length ? '按所选用户的有效凭据勾选，或手动输入' : '所选用户暂无有效凭据，可手动输入 Agent 名'"
                style="width: 100%">
                <el-option v-for="a in deviceEditAgentOptions" :key="a" :label="a" :value="a" />
              </el-select>
              <div class="form-hint">根据所选用户的有效 token 自动列出；只有一个 Agent 时已自动填入。</div>
            </el-form-item>
          </template>
          </template>
        </el-form>
        <template #footer>
          <el-button @click="deviceEditVisible = false">取消</el-button>
          <el-button type="primary" :loading="deviceEditSaving" @click="submitDeviceEdit">保存</el-button>
        </template>
      </el-dialog>

      <!-- 全局弹窗：凭据预览（接入申请页与设置页都可能触发，故放在页面条件之外） -->
      <el-dialog v-if="!me.temporary" v-model="previewVisible" title="凭据预览（尚未发送）" width="920px" :close-on-click-modal="false" @closed="closePreview">
        <template v-if="preview">
          <div style="margin-bottom: 12px">
            <el-button type="primary" plain @click="copyMcpConfig">拷贝 MCP 配置 JSON</el-button>
            <span style="margin-left: 12px; color: #909399">共 {{ preview.count }} 人 · 有效期 {{ preview.valid_days }} 天 · 批次 {{ preview.batch_id }}（30 分钟内可发送）</span>
          </div>
          <el-table :data="preview.results" border max-height="320">
            <el-table-column prop="name" label="姓名" width="120" />
            <el-table-column label="邮箱" width="220">
              <template #default="{ row }">
                <span v-if="row.has_email !== false && row.email">{{ row.email }}</span>
                <el-tag v-else type="info" size="small">仅生成，不发邮件</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="role" label="权限" width="80" />
            <el-table-column label="token">
              <template #default="{ row }"><span class="mono">{{ row.token }}</span></template>
            </el-table-column>
            <el-table-column label="操作" width="110">
              <template #default="{ row }"><el-button size="small" @click="copyToken(row.token)">拷贝 token</el-button></template>
            </el-table-column>
          </el-table>

          <h3 style="margin-top: 16px">邮件正文预览</h3>
          <p style="margin: 4px 0"><strong>主题：</strong>{{ preview.results[0].subject }}</p>
          <pre class="mail-preview">{{ preview.results[0].body }}</pre>
        </template>
        <template #footer>
          <el-button @click="closePreview">仅生成不发邮件</el-button>
          <el-button type="primary" :loading="sending" @click="confirmSend">确认发送邮件</el-button>
        </template>
      </el-dialog>

      <!-- 全局弹窗：v0.24 设备截图预览（元数据 / 下载 / 重新截图 / 旋转） -->
      <el-dialog v-model="screenshotVisible" title="设备截图" width="600px">
        <template v-if="screenshotMeta">
          <el-descriptions :column="2" border size="small" style="margin-bottom: 12px">
            <el-descriptions-item label="设备">{{ screenshotMeta.device_id || screenshotMeta.ip || '-' }}</el-descriptions-item>
            <el-descriptions-item label="截图时间（本地）">{{ formatLocal(screenshotMeta.captured_at) }}</el-descriptions-item>
            <el-descriptions-item label="质量 quality">{{ screenshotMeta.quality }}</el-descriptions-item>
            <el-descriptions-item label="旋转 rotate">{{ screenshotMeta.rotate }}°</el-descriptions-item>
            <el-descriptions-item label="浮点 ABI">{{ screenshotMeta.float_abi }}</el-descriptions-item>
            <el-descriptions-item label="二进制 bin">{{ screenshotMeta.bin }}</el-descriptions-item>
            <el-descriptions-item label="大小">{{ screenshotMeta.bytes }} bytes（{{ humanBytes(screenshotMeta.bytes) }}）</el-descriptions-item>
            <el-descriptions-item label="来源">{{ screenshotMeta.created_by || '-' }}</el-descriptions-item>
          </el-descriptions>
          <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 10px; flex-wrap: wrap">
            <span style="font-size: 13px; color: #606266">旋转</span>
            <el-select v-model="screenshotRotate" style="width: 100px">
              <el-option v-for="r in rotateOptions" :key="r" :label="r + '°'" :value="r" />
            </el-select>
            <el-button type="primary" size="small" :loading="retaking" @click="retakeScreenshot">重新截图</el-button>
            <a v-if="screenshotUrl" :href="screenshotUrl" :download="downloadName" class="shot-download">
              <el-button size="small">下载</el-button>
            </a>
          </div>
          <el-image v-if="screenshotUrl" :key="screenshotUrl" :src="screenshotUrl" fit="contain"
                    class="shot-preview" :preview-src-list="[screenshotUrl]" />
        </template>
        <template #footer><el-button @click="screenshotVisible = false">关闭</el-button></template>
      </el-dialog>

      <!-- 全局弹窗：v0.24 该设备截图历史（缩略图 + 预览 + 单张删除） -->
      <el-dialog v-model="screenshotHistoryVisible" :title="'截图记录 · ' + screenshotHistoryDevice" width="720px">
        <el-table :data="screenshotHistory" border size="small" v-loading="screenshotHistoryLoading" max-height="420">
          <el-table-column label="缩略图" width="120">
            <template #default="{ row }">
              <div style="cursor: pointer" @click="previewScreenshotRecord(row)">
                <el-image :src="apiUrl('/api/screenshots/' + encodeURIComponent(row.file_name))"
                          fit="cover" style="width: 96px; height: 64px" />
              </div>
            </template>
          </el-table-column>
          <el-table-column label="时间（本地）" width="200">
            <template #default="{ row }">{{ formatLocal(row.captured_at) }}</template>
          </el-table-column>
          <el-table-column label="文件" min-width="170" show-overflow-tooltip>
            <template #default="{ row }">{{ row.file_name }}</template>
          </el-table-column>
          <el-table-column label="质量/旋转" width="120">
            <template #default="{ row }">q{{ row.quality }} · {{ row.rotate }}°</template>
          </el-table-column>
          <el-table-column label="大小" width="100">
            <template #default="{ row }">{{ humanBytes(row.bytes) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="150" fixed="right">
            <template #default="{ row }">
              <el-button size="small" link type="primary" @click="previewScreenshotRecord(row)">预览</el-button>
              <el-button size="small" link type="danger" @click="deleteScreenshotRecord(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-empty v-if="!screenshotHistory.length && !screenshotHistoryLoading" description="该设备暂无截图记录" />
        <template #footer><el-button @click="screenshotHistoryVisible = false">关闭</el-button></template>
      </el-dialog>

      <!-- P9 全局弹窗：设备的 WireLog 串口接入情况 -->
      <el-dialog v-model="wlBindDlg.visible"
                 :title="'串口接入 · ' + (wlBindDlg.device ? (wlBindDlg.device.display_name || wlBindDlg.device.device_id) : '')"
                 width="1040px">
        <el-table :data="wlBindDlg.rows" border size="small" v-loading="wlBindDlg.loading" max-height="440">
          <el-table-column label="日志机/路" min-width="160">
            <template #default="{ row }">
              <el-button link type="primary" @click="jumpToWlNode(row.node_id)">
                {{ row.node_display || row.node_id }} · 路{{ row.slot }}
              </el-button>
            </template>
          </el-table-column>
          <el-table-column label="TCP COM（浏览器入口）" min-width="240">
            <template #default="{ row }">
              <a class="wl-com-link" @click="openWlShell(row)">
                {{ row.com_name || row.tty || ('TCP COM ' + row.slot) }}<span class="wl-com-open">↗</span>
              </a>
              <div class="wl-com-sub">
                <span class="wl-endpoint">{{ row.endpoint || '—' }}</span>
                <el-button v-if="row.endpoint" link type="primary" size="small"
                           style="margin-left:4px" @click="copyPortEndpoint(row)">复制</el-button>
              </div>
            </template>
          </el-table-column>
          <el-table-column prop="tty" label="tty" width="110" show-overflow-tooltip />
          <el-table-column label="串口就绪" width="100">
            <template #default="{ row }">
              <el-tag size="small" :type="row.shell_reachable ? 'success' : 'info'"
                      :title="(row.shell_reachable ? '可达' : '未核验') + ' · 上次核验 ' + (row.last_checked_at ? formatLocal(row.last_checked_at) : '—')">
                {{ row.shell_reachable ? '可达' : '未核验' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="shell_mac" label="实测 MAC" width="150" />
          <el-table-column prop="shell_ip" label="实测 IP" width="130" />
        </el-table>
        <el-empty v-if="!wlBindDlg.rows.length && !wlBindDlg.loading" description="该设备当前未绑定任何 WireLog 串口" />
        <template #footer>
          <el-button v-if="canManageWirelogAssociation() && wlBindDlg.device"
            @click="openWirelogAssociation(wlBindDlg.device)">接线</el-button>
          <el-button @click="wlBindDlg.visible = false">关闭</el-button>
        </template>
      </el-dialog>

      <el-dialog v-model="wlAssocDlg.visible" width="1080px" :close-on-click-modal="false"
                 :title="'串口接线 · ' + (wlAssocDlg.device ? (wlAssocDlg.device.display_name || wlAssocDlg.device.device_id) : '')">
        <div v-if="forceSource">
          目标设备
          <el-select v-model="wlAssocDlg.device" value-key="device_id" filterable placeholder="选择目标设备"
            style="width:360px" :disabled="wlAssocDlg.saving" @change="loadWirelogAssociation">
            <el-option v-for="d in devices.filter(d => ['available','pending','offline'].includes(d.status) && !d.locked)"
              :key="d.device_id" :value="d" :label="[d.display_name, d.device_id].join(' · ')" />
          </el-select>
        </div>
        <el-alert v-if="replacement.required && !replacementOptions.length" type="warning" :closable="false"
          title="目标已满三路，所有端口均被占用或受保护，当前无可替换端口" />
        <el-select v-else-if="replacement.required" clearable v-model="replacementRevision" style="width:360px"
          placeholder="目标已满三路，请选择要解除的端口">
          <el-option v-for="r in replacementOptions" :key="r.revision" :value="r.revision"
            :label="r.node_id + ' · 路' + r.slot + ' ' + (r.com_name || '')" />
        </el-select>
        <span v-if="replacementRevision && !wlAssocRows.some(r => r.revision === replacementRevision)">
          已选替换端口在筛选范围外，换绑时仍会解除该端口。
        </span>
        <el-alert v-if="isDeviceLeased(wlAssocDlg.device)" type="warning" :closable="false" show-icon
          title="设备在租，不能改绑" style="margin-bottom:10px" />
        <el-alert v-else type="info" :closable="false" show-icon style="margin-bottom:10px"
          title="先核对当前归属和匹配依据，再确认绑定、改绑或解绑。占用中的串口不可操作。" />
        <div v-if="wlAssocDlg.device" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:8px">
          <el-select :model-value="wlAssocDlg.filters.nodeId" clearable filterable placeholder="全部节点（名称 / IP）"
            style="width:min(380px,100%)" @update:model-value="changeAssociationFilters({ nodeId: $event })">
            <el-option v-for="n in wlAssocNodes" :key="n.id" :value="n.id"
              :label="n.label + ' · 可选 ' + n.available + '/' + n.total" />
          </el-select>
          <el-tag v-if="wlAssocDlg.filters.slot != null" closable @close="wlAssocDlg.filters.slot = null">
            仅路 {{ wlAssocDlg.filters.slot }}
          </el-tag>
          <el-input :model-value="wlAssocDlg.filters.keyword" clearable placeholder="COM / 路号 / 归属 / 设备 ID / MAC / SN"
            style="flex:1;min-width:260px" @update:model-value="changeAssociationFilters({ keyword: $event })" />
          <span>{{ wlAssocRows.length }} / {{ wlAssocDlg.rows.length }} 路</span>
          <el-button link type="primary" @click="clearAssociationFilters">清空筛选</el-button>
          <el-button size="small" :loading="wlAssocDlg.loading" @click="loadWirelogAssociation">刷新</el-button>
        </div>
        <el-table :data="wlAssocRows" border size="small" v-loading="wlAssocDlg.loading || wlAssocDlg.saving" max-height="460">
          <template #empty>
            <el-empty v-if="!wlAssocDlg.loading" :image-size="64"
              :description="wlAssocDlg.device ? '没有符合筛选条件的串口' : '请先选择目标设备'">
              <el-button v-if="wlAssocDlg.device" @click="clearAssociationFilters">清空筛选</el-button>
            </el-empty>
          </template>
          <el-table-column label="节点/路" min-width="150">
            <template #default="{ row }">
              {{ row.node_name || row.node_id }} · 路{{ row.slot }}
              <div class="wl-com-sub">{{ row.node_ip }} {{ row.node_status }}</div>
              <div class="wl-com-sub">{{ row.com_name || ('COM' + row.slot) }}</div>
            </template>
          </el-table-column>
          <el-table-column label="当前归属" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">{{ associationOwnerText(row) }}</template>
          </el-table-column>
          <el-table-column label="匹配依据" min-width="260" show-overflow-tooltip>
            <template #default="{ row }">
              <el-tag v-if="row.match_level" size="small"
                :type="({verified:'success',candidate:'warning',conflict:'danger'})[row.match_level] || 'info'">
                {{ ({verified:'身份吻合',candidate:'待核实',conflict:'有冲突',unknown:'证据不足'})[row.match_level] }}
              </el-tag>
              {{ associationMatchText(row) }}
            </template>
          </el-table-column>
          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <span v-if="row.runtime_busy">{{ row.busy_reasons.join('、') }}</span>
              <span v-else-if="row.last_resource">虚拟设备最后一项</span>
              <el-tag v-else-if="wlAssocAction(row) === 'unbind'" size="small" type="success">本机</el-tag>
              <el-tag v-else size="small" type="info">空闲</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="100" fixed="right">
            <template #default="{ row }">
              <el-button v-if="canManageWirelogAssociation() && wlAssocAction(row) !== 'unbind'"
                size="small" link type="danger" :disabled="!row.can_force_rebind || wlAssocDlg.saving || (row.replace_required && !replacementOptions.length)"
                @click="forceAssociation(row)">强制换绑</el-button>
              <el-tooltip :disabled="canAssociatePort(row, wlAssocDlg.device)"
                :content="wlAssocBlocked(row)" placement="top">
                <span>
                  <el-button size="small" link
                    :type="wlAssocAction(row) === 'unbind' ? 'danger' : 'primary'"
                    :disabled="!canAssociatePort(row, wlAssocDlg.device) || wlAssocDlg.saving"
                    @click="submitWirelogAssociation(row)">
                    {{ associationActionLabel(wlAssocAction(row)) }}
                  </el-button>
                </span>
              </el-tooltip>
            </template>
          </el-table-column>
        </el-table>
        <el-empty v-if="!wlAssocRows.length && !wlAssocDlg.loading" description="暂无可选串口" />
        <template #footer><el-button @click="wlAssocDlg.visible = false">关闭</el-button></template>
      </el-dialog>
    <el-dialog v-model="ptCreateDialog" :title="ptCreateTitle" width="860px" :close-on-click-modal="false">
          <el-alert v-if="ptCreateRow.copy_from" type="info" :closable="false" show-icon style="margin-bottom:10px"
            :title="'已从模板 ' + ptCreateRow.copy_from + ' 完整复制配置（工程命令 / 镜像路径 / 芯片浮点 / 编译服务器 / 固件策略），只需修改有差异的项'" />
          <el-form ref="ptCreateForm" :model="ptCreateRow" :rules="ptCreateRules" label-width="96px" class="pt-grid">
            <el-form-item label="type_code" prop="type_code"><el-input v-model="ptCreateRow.type_code" placeholder="如 moto_ld" /></el-form-item>
            <el-form-item label="名称">
              <el-input v-model="ptCreateRow.display_name" placeholder="展示名，留空则用 type_code" />
              <div class="form-hint">该名称会作为新建设备的默认名称，建议使用人类可读名称，不要与 type_code 相同。</div>
            </el-form-item>
            <el-form-item label="有屏"><el-switch v-model="ptCreateRow.has_screen" /></el-form-item>
            <el-form-item label="有灯"><el-switch v-model="ptCreateRow.has_led" /></el-form-item>
            <el-form-item label="串口数"><el-input-number v-model="ptCreateRow.serial_count" :min="0" /></el-form-item>
            <el-form-item label="ADB 端口"><el-input-number v-model="ptCreateRow.adb_port" :min="1" :max="65535" /></el-form-item>
            <el-form-item label="机型匹配正则"><el-input v-model="ptCreateRow.model_pattern" placeholder="留空则不按型号自动归档" /></el-form-item>
            <el-form-item label="编译服务器">
              <el-select v-model="ptCreateRow.build_server_id" clearable placeholder="不绑定" style="width: 100%">
                <el-option v-for="b in buildServers" :key="b.server_id" :label="b.name + '（' + b.host + '）'" :value="b.server_id" />
              </el-select>
            </el-form-item>
            <el-form-item label="主芯片型号"><el-input v-model="ptCreateRow.chip_model" placeholder="如 Cortex-A7（探测可自动回填）" /></el-form-item>
            <el-form-item label="defconfig" prop="defconfig"><el-input v-model="ptCreateRow.defconfig" placeholder="project_moto_ld_defconfig" /></el-form-item>
            <el-form-item label="浮点 ABI">
              <el-select v-model="ptCreateRow.float_abi" style="width: 100%">
                <el-option label="auto（探测自动判定）" value="auto" />
                <el-option label="hard（硬浮点 / vxosdbg）" value="hard" />
                <el-option label="soft（软浮点 / xosdbg）" value="soft" />
              </el-select>
            </el-form-item>
            <el-form-item label="SDK 获取命令" prop="sdk_repo_cmd" class="pt-full"><el-input v-model="ptCreateRow.sdk_repo_cmd" type="textarea" :rows="2" placeholder="repo init -u http://.../manifest; repo sync -j8" /></el-form-item>
            <el-form-item label="编译命令" prop="build_cmd" class="pt-full"><el-input v-model="ptCreateRow.build_cmd" type="textarea" :rows="2" placeholder="make distclean && make xxx_defconfig && make xos -j8" /></el-form-item>
            <el-form-item label="镜像路径" prop="image_path">
              <el-input v-model="ptCreateRow.image_path" :placeholder="ptCreateRow.flash_method === 'image' ? '编译机上的镜像 script.ini 路径或 qmimages 目录' : 'out/qm10xd_linux/qmimages/'" />
              <div v-if="ptCreateRow.flash_method === 'image'" class="form-hint">镜像升级：填写编译机上的 script.ini 路径或 qmimages 目录。</div>
            </el-form-item>
            <el-form-item label="升级方式">
              <el-select v-model="ptCreateRow.flash_method" style="width: 100%">
                <el-option label="DB 升级（默认）" value="db" />
                <el-option label="镜像升级" value="image" />
                <el-option label="不支持远程升级" value="unsupported" />
              </el-select>
              <div class="form-hint">决定刷机入口默认走 DB / 镜像，或直接拒绝远程升级。</div>
            </el-form-item>
            <el-form-item v-if="ptCreateRow.flash_method === 'db'" label="DB 路径" class="pt-full">
              <div style="display:flex; gap:8px; width:100%">
                <el-input v-model="ptCreateRow.db_project_name" placeholder="工程名 / 相对路径 / http(s) URL / 局域网地址如 \\host\path" style="flex:1" />
                <el-button :loading="ptCreateRow.db_probing" @click="probeDbFeatures(ptCreateRow)">探测特征</el-button>
              </div>
              <div v-if="ptCreateRow.db_features && ptCreateRow.db_features.length" style="margin-top:8px">
                <div class="form-hint" style="margin-bottom:4px">候选特征（AND 过滤版本目录名）：</div>
                <el-checkbox-group v-model="ptCreateRow.feature_filter">
                  <el-checkbox v-for="f in ptCreateRow.db_features" :key="f.name" :label="f.name">
                    {{ f.name }}（{{ f.count }} 个目录）
                  </el-checkbox>
                </el-checkbox-group>
              </div>
            </el-form-item>
            <el-alert v-if="ptCreateRow.flash_method === 'unsupported'" type="warning" :closable="false" show-icon style="margin-bottom:10px"
              title="该机型已标记为不支持远程升级，刷机入口将返回 FLASH_UNSUPPORTED" />
            <el-form-item label="硬件 FPU"><el-switch v-model="ptCreateRow.has_fpu" /></el-form-item>
            <el-form-item label="允许不完整"><el-checkbox v-model="ptAllowIncomplete">允许不完整（仅测试）</el-checkbox></el-form-item>
            <el-form-item label="备注" class="pt-full"><el-input v-model="ptCreateRow.notes" type="textarea" :rows="2" placeholder="其他备注" /></el-form-item>
          </el-form>
          <template #footer>
            <el-button @click="ptCreateDialog = false">取消</el-button>
            <el-button type="primary" :loading="ptCreateSaving" @click="submitPtCreate">{{ ptCreateRow.copy_from ? '派生' : '新增' }}</el-button>
          </template>
        </el-dialog>

    <el-dialog v-model="tombDialog" title="COMRes 忽略名单（不再自动登记）" width="720px">
      <div style="display: flex; gap: 8px; margin-bottom: 10px">
        <el-input v-model="tombQuery" placeholder="搜索 match_key / 设备名 / ID" clearable
          style="flex: 1" @keyup.enter="loadTombstones" @clear="loadTombstones" />
        <el-button :loading="tombLoading" @click="loadTombstones">搜索</el-button>
      </div>
      <div style="font-weight:600;margin:4px 0 6px">设备忽略（按 MAC / SN，换板会产生新设备）</div>
      <el-table :data="tombDeviceItems" v-loading="tombLoading" border size="small" max-height="260">
        <el-table-column prop="match_key" label="match_key (mac/sn)" min-width="150" show-overflow-tooltip />
        <el-table-column prop="display_name" label="来源设备名" width="160" show-overflow-tooltip>
          <template #default="{ row }">{{ row.display_name || '-' }}</template>
        </el-table-column>
        <el-table-column prop="node_id" label="来源节点" width="110" show-overflow-tooltip>
          <template #default="{ row }">{{ row.node_id || '-' }}</template>
        </el-table-column>
        <el-table-column prop="created_by" label="操作人" width="120" show-overflow-tooltip>
          <template #default="{ row }">{{ row.created_by || '-' }}</template>
        </el-table-column>
        <el-table-column prop="created_at" label="忽略时间" width="150">
          <template #default="{ row }">{{ formatLocal(row.created_at) }}</template>
        </el-table-column>
        <el-table-column prop="reason" label="原因" width="100" />
        <el-table-column label="操作" width="120">
          <template #default="{ row }">
            <el-button link type="primary" size="small" @click="restoreTombstone(row)">恢复自动登记</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div style="font-weight:600;margin:14px 0 6px">端口忽略（按 节点+COM+适配器，换板也不再登记）</div>
      <el-table :data="tombPortItems" v-loading="tombLoading" border size="small" max-height="220">
        <el-table-column prop="match_key" label="match_key (port:...)" min-width="170" show-overflow-tooltip />
        <el-table-column label="端口" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            {{ [row.node_id, row.com_name, row.usb_serial].filter(Boolean).join(' · ') || '-' }}
          </template>
        </el-table-column>
        <el-table-column prop="created_by" label="操作人" width="120" show-overflow-tooltip>
          <template #default="{ row }">{{ row.created_by || '-' }}</template>
        </el-table-column>
        <el-table-column prop="created_at" label="忽略时间" width="150">
          <template #default="{ row }">{{ formatLocal(row.created_at) }}</template>
        </el-table-column>
        <el-table-column prop="reason" label="原因" width="100" />
        <el-table-column label="操作" width="120">
          <template #default="{ row }">
            <el-button link type="primary" size="small" @click="restoreTombstone(row)">恢复该端口</el-button>
          </template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="tombDialog = false">关闭</el-button>
      </template>
    </el-dialog>
        </el-main>
  </el-container>
</template>

<style>
.serial-row-bound {
  color: var(--el-text-color-disabled);
  background: var(--el-fill-color-lighter);
}
.wl-config-bar {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  margin-top: 16px;
  padding: 10px 14px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  background: var(--el-fill-color-lighter);
}
.wl-config-title { font-size: 14px; font-weight: 600; white-space: nowrap; }
.wl-config-title em { font-style: normal; font-weight: 400; font-size: 12px; color: var(--el-text-color-secondary); }
.wl-config-form .el-form-item { margin: 0 10px 0 0; }
.wl-config-form .el-form-item__label { padding-right: 6px; font-size: 12px; }
/* 串口资源表：TCP COM 为主键 */
.wl-com-link {
  font-size: 15px;
  font-weight: 600;
  color: var(--el-color-primary);
  cursor: pointer;
}
.wl-com-link:hover { text-decoration: underline; }
.wl-com-open { font-size: 12px; margin-left: 4px; font-weight: 400; }
.wl-com-sub { font-size: 12px; color: var(--el-text-color-secondary); line-height: 1.5; margin-top: 2px; }
.wl-endpoint { font-family: Consolas, Monaco, "Courier New", monospace; font-size: 12px; }
.wl-source-link { padding: 0 !important; font-size: 13px; font-weight: 600; }
.auth-screen { display: flex; align-items: center; justify-content: center; min-height: 100vh; background: #f5f7fa; }
.login-bg {background:radial-gradient(ellipse at 50% 0,#e6f1ff,transparent 70%),#f5f8fc; font-family:system-ui,sans-serif; color:#152e4c}
.login-panel {box-sizing:border-box; width:min(432px,92vw); margin:22px 0; padding:30px; border:1px solid #dfe8f2; border-radius:20px; background:white; box-shadow:0 14px 46px #223b6010}
.login-panel header,.login-panel header b,.login-panel header button{display:flex;align-items:center;gap:7px}
.login-panel header{justify-content:space-between}
.login-panel header b span{background:#1862cc;color:white;padding:4px 9px;border-radius:9px}
.login-panel header button{border:0;color:#175ab8;font-size:14px;background:#eef5ff;padding:8px 10px;border-radius:9px;cursor:pointer}
.login-panel header button:hover{background:#daebff}
.login-panel h2{font-size:23px;margin:26px 0 8px}
.login-panel form p{font-size:14px;line-height:1.6;color:#536981;margin:0 0 22px}
.login-panel form label[for]{display:block;font-size:14px;font-weight:600;margin:0 0 8px}
.login-panel form .el-button{margin-top:18px;width:100%;background:#1964cc;border:none;border-radius:9px}
.wechat-hint{margin-top:18px;border-radius:10px;padding:12px 14px;font-size:14px;line-height:1.7;background:#edf5ff;color:#365a84}
.login-panel .el-checkbox{margin-top:12px}
.login-panel form .el-button.is-disabled{background:#789ecf}
.phone-top{position:fixed;top:0;left:0;right:0;height:58px;display:flex;align-items:center;gap:9px;padding-left:12px;background:white;border-bottom:1px solid #e6edf4;z-index:1001;color:#153351;font:16px system-ui,sans-serif}
.phone-top > button:first-child{font:23px system-ui,sans-serif;background:none;border:0;color:inherit;padding:6px}
.phone-mask{position:fixed;inset:58px 0 0;z-index:998;background:#172c4777;border:0}
.phone-shell .app-aside{position:fixed;inset:58px auto 0 0;z-index:999;background:white;width:min(280px,80vw)!important}
.phone-shell .app-aside:not(.expanded),.phone-shell .app-brand{display:none!important}
.phone-shell .app-main{padding:70px 12px 12px}
.phone-shell .device-stats-grid > .ov-card{flex:1 1 28%;max-width:calc((100% - 24px)/3)}
.phone-shell .ov-card .el-card__body{padding:12px}
.phone-shell .device-status-bar{font-size:11px}
@media(max-width:480px){.login-panel{padding:22px}.login-panel header b{font-size:14px}}
.auth-card { width: 420px; }
.auth-card h2 { margin-top: 0; }
.err { color: #f56c6c; font-size: 13px; }
/* 1.2.8：侧栏/主区允许收缩，禁止整页横向滚动；长文本 anywhere 换行 */
.app-shell,
.app-aside,
.app-main,
.el-aside,
.el-main { min-width: 0; }
.app-main,
.el-main { overflow-x: hidden; }
.app-brand {
  display: flex; align-items: baseline; gap: 0; padding: 16px; font-weight: 700;
  min-width: 0;
}
.app-brand-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.feedback-entry {
  display:flex; align-items:center; gap:9px; margin:10px 12px; padding:11px 12px;
  border-radius:8px; color:#245a9f; background:#edf5ff; font-size:14px; text-decoration:none;
}
.feedback-entry:hover { background:#deedff; color:#174eae }
.feedback-entry span { margin-left:auto }
.feedback-summary { display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; white-space:pre-wrap }
.user-box {
  padding: 12px 16px; border-top: 1px solid #eee;
  min-width: 0; overflow: hidden;
}
.user-name { font-weight: 600; overflow-wrap: anywhere; }
.user-email {
  font-size: 12px; color: #909399;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.user-email-only { font-weight: 600; color: #303133; }
.mono { font-family: Consolas, Monaco, "Courier New", monospace; font-size: 12px; word-break: break-all; overflow-wrap: anywhere; }
.mail-preview { background: #f5f7fa; border: 1px solid #e4e7ed; border-radius: 4px; padding: 12px; max-height: 260px; overflow: auto; font-family: Consolas, Monaco, "Courier New", monospace; font-size: 12px; white-space: pre-wrap; }
.title-version {
  margin-left: 6px; font-size: 11px; font-weight: 400; color: #909399;
  flex-shrink: 0; white-space: nowrap; cursor: pointer; user-select: none;
}
.device-status-bar {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;
  background: #f5f7fa; border: 1px solid #ebeef5; border-radius: 6px;
  padding: 6px 12px; margin-bottom: 8px; color: #909399; font-size: 12px; line-height: 1.5;
}
/* 统计卡：≥1400 七列一排 / ≥1100 四列 / ≥800 三列 / <800 两列；末行居中 */
.device-stats-grid {
  --ov-gap: 12px;
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  align-items: stretch;
  gap: var(--ov-gap);
  margin: 0 0 10px;
}
.device-stats-grid > .ov-card {
  flex: 0 0 calc((100% - var(--ov-gap)) / 2);
  max-width: calc((100% - var(--ov-gap)) / 2);
  min-width: 0;
  box-sizing: border-box;
}
@media (min-width: 800px) {
  .device-stats-grid > .ov-card {
    flex-basis: calc((100% - 2 * var(--ov-gap)) / 3);
    max-width: calc((100% - 2 * var(--ov-gap)) / 3);
  }
}
@media (min-width: 1100px) {
  .device-stats-grid > .ov-card {
    flex-basis: calc((100% - 3 * var(--ov-gap)) / 4);
    max-width: calc((100% - 3 * var(--ov-gap)) / 4);
  }
}
@media (min-width: 1400px) {
  .device-stats-grid > .ov-card {
    flex: 1 1 0;
    flex-basis: 0;
    max-width: none;
    min-width: 150px;
  }
}
.ov-card {
  --el-card-bg-color: #fbfcfe;
  --el-card-border-color: #e5e8ef;
  cursor: pointer;
  transition: box-shadow .2s, border-color .2s, background-color .2s, transform .15s;
  border-radius: 12px;
  background: #fbfcfe;
  border: 1px solid #e5e8ef;
  color: #111827;
  box-shadow: 0 1px 2px rgba(16, 24, 40, .04), 0 1px 3px rgba(16, 24, 40, .06);
  height: 100%;
  min-height: 96px;
}
.ov-card :deep(.el-card__body) {
  padding: 12px 14px; background: transparent; height: 100%; box-sizing: border-box;
  display: flex; flex-direction: column; justify-content: flex-start;
}
.ov-card:hover {
  border-color: #bfdbfe;
  box-shadow: 0 2px 8px rgba(37, 99, 235, .10);
  transform: translateY(-1px);
}
.ov-card.is-active {
  border-color: #2563eb;
  background: #eff6ff;
  --el-card-bg-color: #eff6ff;
  box-shadow: 0 0 0 1px #2563eb inset, 0 2px 8px rgba(37, 99, 235, .12);
}
.ov-label { color: #6b7280; font-size: 12px; line-height: 1.3; }
.ov-num {
  font-size: 28px; line-height: 1.15; margin-top: 6px; font-weight: 700; color: #111827;
  font-variant-numeric: tabular-nums; letter-spacing: -0.02em;
}
.ov-sub { margin-top: auto; padding-top: 4px; font-size: 11px; color: #9ca3af; line-height: 1.3; min-height: 1.3em; }
.ov-sub-spacer { visibility: hidden; }
.ov-total { color: #111827; }
.ov-online { color: #16a34a; }
.ov-offline { color: #dc2626; }
.ov-pending { color: #d97706; }
.ov-allocated { color: #2563eb; }
.ov-idle { color: #16a34a; }
.ov-comres { color: #111827; }
.product-chips {
  display: flex; flex-wrap: wrap; gap: 8px; overflow-x: visible; padding: 2px 0 8px;
  min-width: 0; max-width: 100%;
}
.product-chip {
  flex: 0 0 auto; border: 1px solid #dcdfe6; background: #fff; color: #606266;
  border-radius: 999px; padding: 4px 12px; font-size: 12px; cursor: pointer; line-height: 1.4;
}
.product-chip:hover { border-color: #409eff; color: #409eff; }
.product-chip.is-active { border-color: #409eff; background: #ecf5ff; color: #409eff; }
.product-chip-more { color: #909399; }
.cat-card { cursor: pointer; transition: box-shadow .2s, border-color .2s, transform .2s; }
.cat-card:hover { box-shadow: 0 6px 18px rgba(64, 158, 255, .18); border-color: #409eff; transform: translateY(-2px); }
.search-match { color: #409eff; font-size: 13px; white-space: nowrap; }
.detail-pager { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-top: 12px; }
/* 窄窗口下工具行 / 搜索框 / 分页允许换行，避免主区出现横向滚动 */
.detail-tools { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.device-search { width: min(280px, 100%); }
.detail-pager .el-pagination { flex-wrap: wrap; row-gap: 6px; }
/* 1.2.7：状态栏长文本换行；品类卡名称过长省略，避免撑破卡片 */
.device-status-bar > span { min-width: 0; white-space: normal; overflow-wrap: anywhere; }
.cat-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

/* 1.2.7：设置页两列网格在中等宽度改单列（2×165px 容不下 160px label） */
@media (max-width: 900px) {
  .settings-grid-form.settings-grid-form { grid-template-columns: minmax(0, 1fr); }
}

/* 1.2.7 窄窗口（≤520px）：表单单列 + label 置顶；chips 换行；数字卡不溢出 */
@media (max-width: 520px) {
  .settings-grid-form.settings-grid-form { grid-template-columns: minmax(0, 1fr); }
  .el-form--label-right .el-form-item { display: block; }
  .el-form--label-right .el-form-item__label {
    width: auto !important; justify-content: flex-start; padding: 0 0 2px;
  }
  .el-form--label-right .el-form-item__content { margin-left: 0 !important; }
  .product-chips { flex-wrap: wrap; overflow-x: visible; }
  .ov-num { font-size: 22px; min-width: 0; overflow-wrap: anywhere; }
  /* 2 列在 380 宽下只剩 64px，标签会被挤成竖排；窄屏改单列 */
  .device-stats-grid > .ov-card { flex: 1 1 100%; max-width: 100%; }
  .ov-label, .ov-sub { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
}
.detail-range { color: #909399; font-size: 13px; }
.shot-download { display: inline-block; text-decoration: none; }
.shot-preview { width: 100%; height: 52vh; display: block; }
.device-table { font-size: 12px; }
/* v0.28.1：状态标签在表格重建时可能卡在 transition 起始态（opacity 0 / scaleX 0），
   导致状态列看起来空白。这里兜底强制可见，动画只影响观感、不影响判读。 */
.el-tag {
  opacity: 1 !important;
  transform: none !important;
}

.device-table-wrap { width: 100%; max-width: 100%; min-width: 0; overflow-x: auto; }
.device-table :deep(.el-table__cell) { padding: 3px 0; }
.device-table :deep(.cell) { font-size: 12px; line-height: 1.4; padding-left: 6px; padding-right: 6px; }
.device-table :deep(.el-table__header .cell) { font-size: 12px; font-weight: 600; }
.pt-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); column-gap: 16px; }
.pt-grid :deep(.el-form-item) { margin-bottom: 14px; }
.pt-grid .pt-full { grid-column: 1 / -1; }
.shot-preview :deep(.el-image__inner) { width: 100%; height: 100%; object-fit: contain; }
.settings-grid-form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px 18px; }
.settings-grid-form.settings-grid-form .settings-grid-full { grid-column: 1 / -1; }
.intro-toolbar { display: flex; justify-content: flex-end; margin-bottom: 8px; }
.intro-open { color: var(--el-color-primary); text-decoration: none; font-size: 13px; }
.intro-open:hover { text-decoration: underline; }
.form-hint { font-size: 12px; color: #909399; line-height: 1.5; margin-top: 4px; }
/* COMRes 子页签：与统计卡同风格（浅色、12px 圆角） */
.comres-subtabs {
  display: flex; flex-wrap: wrap; gap: 10px; margin: 4px 0 14px;
}
.comres-subtab {
  flex: 0 0 auto; min-width: 96px; padding: 10px 16px;
  border: 1px solid #e5e8ef; border-radius: 12px;
  background: #fbfcfe; color: #111827; font-size: 13px; font-weight: 600;
  cursor: pointer; line-height: 1.3;
  box-shadow: 0 1px 2px rgba(16, 24, 40, .04), 0 1px 3px rgba(16, 24, 40, .06);
  transition: box-shadow .2s, border-color .2s, background-color .2s, transform .15s;
}
.comres-subtab:hover {
  border-color: #bfdbfe; box-shadow: 0 2px 8px rgba(37, 99, 235, .10); transform: translateY(-1px);
}
.comres-subtab.is-active {
  border-color: #2563eb; background: #eff6ff;
  box-shadow: 0 0 0 1px #2563eb inset, 0 2px 8px rgba(37, 99, 235, .12);
}
.comres-panel {
  --el-card-bg-color: #fbfcfe;
  --el-card-border-color: #e5e8ef;
  border-radius: 12px;
  background: #fbfcfe;
  border: 1px solid #e5e8ef;
  box-shadow: 0 1px 2px rgba(16, 24, 40, .04);
}
.comres-settings-row {
  display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
}
.pkg-upload-box {
  border: 1px solid #ebeef5; border-radius: 12px; padding: 12px 14px; background: #fff;
}
.pkg-upload-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 12px;
  align-items: end;
}
.pkg-upload-action { display: flex; align-items: end; }
@media (max-width: 899px) {
  .pkg-upload-grid { grid-template-columns: 1fr; }
}
/* COMRes：无串口资源 / 失效资源灰显 */
.comres-muted { color: #c0c4cc; }
.pr-device-link {
  color: var(--el-color-primary);
  text-decoration: none;
  cursor: pointer;
}
.pr-device-link:hover { text-decoration: underline; }
/* PT3b 设备独立页 */
.dev-link {
  color: inherit;
  text-decoration: none;
  cursor: pointer;
}
.dev-link:hover {
  color: var(--el-color-primary);
  text-decoration: underline;
}
.dev-page { max-width: 1400px; }
.dev-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}
.dev-head-left {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.dev-head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.dev-title { margin: 0; font-size: 18px; }
.dev-owner { color: #909399; font-size: 13px; }
.dev-section { margin-bottom: 16px; }
.dev-section .el-card__header { padding: 10px 14px; font-weight: 600; }
.dev-section .el-card__body { padding: 12px 14px; }
.dev-power-head {
  display: flex; align-items: center; justify-content: space-between;
  gap: 8px; flex-wrap: wrap;
}
.dev-power-node {
  display: flex; align-items: center; gap: 6px; font-weight: 400;
}
.dev-power-bound { margin-bottom: 8px; }
.dev-power-cand { margin-top: 4px; border: none; }
.dev-power-cand .el-collapse-item__header { font-size: 13px; font-weight: 600; height: 36px; line-height: 36px; }
.dev-power-cand .el-collapse-item__wrap { border-bottom: none; }
.dev-power-cand .el-collapse-item__content { padding-bottom: 4px; }
.kv-mono {
  font-family: Consolas, Monaco, "Courier New", monospace;
  font-size: 12px;
  word-break: break-all;
}
.cap-kind-block { margin-bottom: 12px; }
.cap-kind-title {
  font-size: 13px; font-weight: 600; color: #606266;
  margin: 4px 0 8px;
}
.cap-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 12px;
}
.cap-lease-bar {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  flex-wrap: wrap;
  font-size: 12px; margin-bottom: 10px; padding: 6px 10px; border-radius: 6px;
}
.cap-lease-bar-main { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.cap-lease-bar-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.cap-lease-origin { color: #606266; font-size: 12px; }
.cap-lease-bar--other { background: #fef0f0; color: #c45656; }
.cap-lease-bar--mine { background: #f0f9eb; color: #67c23a; }
.cap-lease-bar--none { background: #f4f4f5; color: #909399; }
.cap-row {
  align-items: stretch;
  overflow-x: hidden;
  flex-wrap: wrap;
}
.cap-col {
  display: flex;
  margin-bottom: 12px;
  min-width: 0;
}
.cap-card {
  border: 1px solid var(--el-border-color-lighter, #ebeef5);
  border-radius: 8px;
  padding: 10px 12px;
  background: #fff;
  min-width: 0;
}
.cap-card--stretch {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.cap-card--dim { opacity: 0.65; }
.cap-card--lease-blocked { pointer-events: none; }
.cap-card-head {
  display: flex; align-items: flex-start; justify-content: space-between;
  gap: 8px; margin-bottom: 8px; min-width: 0;
}
.cap-card-title {
  display: flex; flex-direction: column; align-items: flex-start; gap: 4px;
  min-width: 0; flex: 1;
}
.cap-card-tags { display: flex; align-items: center; gap: 4px; flex-shrink: 0; }
.cap-card-name {
  font-weight: 600; font-size: 13px;
  min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  max-width: 100%;
}
.cap-card-row {
  display: flex; align-items: center; gap: 8px;
  font-size: 12px; margin-bottom: 4px;
  min-width: 0;
}
.cap-card-row--note { align-items: flex-start; }
.cap-card-row--note .comres-muted { flex-shrink: 0; }
.cap-note {
  flex: 1;
  min-width: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.cap-ep {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cap-card-actions {
  display: flex; flex-wrap: wrap; align-items: center; gap: 4px;
  margin-top: auto;
  padding-top: 8px;
}
.cap-detail-collapse {
  margin-top: 6px;
  border: none;
}
.cap-detail-collapse .el-collapse-item__header {
  height: 28px; line-height: 28px; font-size: 12px; font-weight: 500; border: none;
}
.cap-detail-collapse .el-collapse-item__wrap { border: none; }
.cap-detail-collapse .el-collapse-item__content { padding-bottom: 2px; }
.dev-power-config { border: none; }
.dev-power-config .el-collapse-item__header {
  font-size: 13px; font-weight: 600; height: 36px; line-height: 36px;
}
.dev-power-config .el-collapse-item__wrap { border-bottom: none; }
.adb-debug { margin-top: 8px; }
.adb-quick {
  display: flex; align-items: center; flex-wrap: wrap; gap: 2px 6px;
  margin-bottom: 6px;
}
.adb-toolbar {
  display: flex; align-items: center; flex-wrap: wrap; gap: 4px 10px;
  margin-top: 4px;
}
.adb-err { color: #f56c6c; font-size: 12px; margin: 6px 0 0; }
.adb-out {
  margin: 8px 0 0;
  background: #0c0e14;
  border: 1px solid var(--el-border-color-lighter, #ebeef5);
  border-radius: 4px;
  color: #c9d1d9;
}
.adb-out-meta {
  padding: 4px 8px;
  font-size: 11px;
  color: #8b949e;
  border-bottom: 1px solid #21262d;
  font-family: Consolas, Monaco, "Courier New", monospace;
}
.adb-out-body {
  margin: 0;
  max-height: 220px;
  overflow: auto;
  padding: 8px;
  font-family: Consolas, Monaco, "Courier New", monospace;
  font-size: 11px;
  line-height: 1.45;
  white-space: pre;
  word-break: normal;
}
.pr-bind-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  width: 100%;
  align-items: center;
}
.comres-no-serial { color: #c0c4cc; }
.comres-no-serial .cell { color: #c0c4cc; }
.comres-unauthorized { color: #c0c4cc; }
.comres-unauthorized .cell { color: #c0c4cc; }
.comres-inactive { color: #c0c4cc; }
.comres-inactive .cell { color: #c0c4cc; }
.comres-auth-card {
  border: 1px solid var(--el-border-color-lighter, #ebeef5);
  border-radius: 8px;
  padding: 12px;
  margin-bottom: 10px;
  background: var(--el-fill-color-blank, #fff);
}
/* t981：设备指纹抽屉（紧凑卡片） */
.fp-summary {
  display: flex; align-items: center; gap: 8px;
  padding: 7px 12px; margin-bottom: 10px;
  background: #f7f9fc; border: 1px solid #e5e8ef; border-radius: 10px;
}
.fp-summary-text { font-size: 12px; color: #6b7280; }
.fp-summary-time { margin-left: auto; font-size: 12px; color: #9aa1ac; white-space: nowrap; }
.fp-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.fp-section-card {
  --el-card-bg-color: #fbfcfe;
  --el-card-border-color: #e5e8ef;
  margin-bottom: 10px;
  border-radius: 10px;
  background: #fbfcfe;
  border: 1px solid #e5e8ef;
  box-shadow: 0 1px 2px rgba(16, 24, 40, .04);
}
.fp-section-card .el-card__header {
  padding: 7px 12px; font-size: 13px; font-weight: 600;
  border-bottom: 1px solid #eef1f6;
}
.fp-section-card .el-card__body { padding: 8px 12px; }
.fp-desc .el-descriptions__label {
  width: 76px; white-space: nowrap; color: #6b7280;
  padding: 6px 8px !important; font-weight: 400;
}
.fp-desc .el-descriptions__content {
  padding: 6px 8px !important; font-size: 12px; word-break: break-all;
}
.fp-desc-mono .el-descriptions__label { width: 104px; }
.fp-net-table .el-table__cell { padding: 5px 0; }
.fp-empty-line { font-size: 12px; color: #9aa1ac; padding: 2px 2px 4px; }
.fp-raw-collapse .el-collapse-item__header { font-size: 12px; height: 36px; line-height: 36px; }
.fp-raw {
  margin: 0; padding: 10px 12px; max-height: 280px; overflow: auto;
  background: #f5f7fa; border: 1px solid #e4e7ed; border-radius: 8px;
  white-space: pre-wrap; word-break: break-all; font-size: 12px;
}
@media (max-width: 720px) {
  .fp-grid { grid-template-columns: 1fr; gap: 0; }
}

/* v0.42 设备资源包：一套设备一张卡 */
.bundle-card {
  border: 1px solid #e4e7ed; border-radius: 8px;
  padding: 10px 12px; margin-bottom: 10px; background: #fff;
}
.bundle-head {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding-bottom: 6px; border-bottom: 1px dashed #ebeef5; margin-bottom: 6px;
}
.bundle-row {
  display: flex; align-items: center; gap: 8px; padding: 3px 0;
}
.bundle-label {
  width: 42px; flex: 0 0 42px; color: #909399; font-size: 12px;
}
.bundle-serial { padding: 2px 0; }
.recover-out {
  margin: 0; padding: 10px 12px; max-height: 320px; overflow: auto;
  background: #0f1115; color: #d7dbe7; border-radius: 8px;
  white-space: pre-wrap; word-break: break-all; font-size: 12px;
}
.sched-dev { line-height: 1.35; min-width: 0; }
.sched-dev-r1, .sched-dev-r2, .sched-dev-r3 {
  display: flex; align-items: center; gap: 6px; min-width: 0; flex-wrap: wrap;
}
.sched-dev-r2 { margin-top: 2px; }
.sched-dev-r3 { margin-top: 2px; }
.sched-dev-name {
  color: #303133; font-weight: 600; max-width: calc(100% - 124px);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: inline-block; vertical-align: bottom;
}
.sched-dev-ip { color: #909399; font-size: 12px; white-space: nowrap; }
.sched-dev-id { flex: 0 0 14ch; justify-content: flex-start; white-space: nowrap; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px; }
.sched-dev-chip { max-width: 100%; }
.sched-dev-chip .el-tag__content { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sched-health-dot {
  width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex: 0 0 auto;
}
.sched-health-dot--ok { background: #67c23a; }
.sched-health-dot--warn { background: #e6a23c; }
.sched-health-dot--bad { background: #f56c6c; }
.sched-lease-ops { display: flex; flex-wrap: nowrap; gap: 4px; align-items: center; }
.sched-lease-id { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px; }
.sched-applicant-name {
  color: #303133; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.sched-applicant-email {
  color: #909399; font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.sched-purpose {
  display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2;
  overflow: hidden; word-break: break-word; line-height: 1.35;
}
.sched-ellipsis {
  display: inline-block; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; vertical-align: bottom;
}

/* 防 descriptions 表格列被长串挤爆（v1.2.25）：
 * el-descriptions 用原生 table + auto 布局，单元格里若出现不可断行的长串
 * （固件串/40位哈希/路径，或 el-tag 内 white-space:nowrap 的文本），
 * 该列 min-content 撑到数百 px，其余列被压到 1 个字宽，整张卡片呈竖排。
 * 统一让内容区可任意断行、标签允许折行，表格即可按可用宽度正常分配。 */
.el-descriptions__content {
  min-width: 0;
  word-break: break-word;
  overflow-wrap: anywhere;
}
.el-descriptions__content .el-tag {
  max-width: 100%;
  height: auto;
  white-space: normal;
}
.el-descriptions__content .el-tag .el-tag__content {
  white-space: normal;
  word-break: break-all;
  overflow-wrap: anywhere;
  text-overflow: clip;
  overflow: hidden;
}
.el-descriptions__content .el-tag + .el-tag {
  margin-left: 6px;
}
.el-descriptions__label {
  word-break: keep-all;
}
</style>
