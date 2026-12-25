<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  STATE_TEXT, bindingHint, canEditBinding, canReuseCard, claimInstruction, conflictBindingHint,
  creationPayload, debugLeaseConfirmText, deviceEditPayload, editPool, filterEditPool, idsChanged, idleTcpTarget, labelsFor, liveChannel,
  locateBoundCard, lookupPool, nodeOptions, otherBoundPower, parseCatalog, powerCount, resourceLabel, resourceLocked, rolesFor, sections,
  shareFields, shareScopeText,
} from './debug-resources.mjs'
import EntityId from './EntityId.vue'
import EntityName from './EntityName.vue'
import DebugCapability from './DebugCapability.vue'
import { displayDeviceName } from './scheduleIds.js'

const props = defineProps({ detail: Boolean, initialSearch: String, admin: Boolean, api: { type: Function, required: true } })
const emit = defineEmits(['open', 'back'])
const open = ref(props.detail), creating = ref(false), busy = ref(false)
const cards = ref([]), resources = ref([]), bound = ref([]), uniqueBind = ref(false), nodes = ref([]), ids = ref([])
const advanced = ref(false)
const search = ref(''), notes = ref({}), board = ref({}), error = ref(''), conflict = ref(null)
const contacts = ref([])
const createShare = ref({ share_scope: 'shared', allowed_emails: [], allowed_agent_labels: [] })
const createAgentInfo = ref({}), createAgentSeen = ref(new Set()), createAgentAuto = ref(new Set())
const editAgentInfo = ref({}), editAgentSeen = ref(new Set()), editAgentAuto = ref(new Set())
const createAgentOptions = computed(() => pickAgentOptions(createAgentInfo.value, createShare.value.allowed_emails))
const editAgentOptions = computed(() => pickAgentOptions(editAgentInfo.value, editor.value?.changes?.allowed_emails || []))
const focus = ref(''), instruction = ref(null), manual = ref(false), now = ref(Date.now())
const options = computed(() => nodeOptions(resources.value))
const groups = computed(() => sections(resources.value, nodes.value, search.value))
const picked = computed(() => resources.value.filter(r => ids.value.includes(r.resource_id)))
const powers = computed(() => powerCount(picked.value))
const waiting = computed(() => cards.value.filter(c => c.state === 'RESERVED').length)
const state = STATE_TEXT
const channels = c => [...c.serial_channels, ...c.power_channels]
const left = c => Math.max(0, Math.ceil((c.until - now.value) / 60000))
const locked = r => resourceLocked(r, picked.value, ids.value)
const pool = computed(() => lookupPool(resources.value, bound.value))
const cardFocus = ref('')
const detailCard = ref(null)
const retry = ref(null)
const failed = r => conflict.value?.node_id === r.node_id && conflict.value.key === r.key
let heartbeatSeconds = 0
let timer, refreshing = false, version = 0, lastBeat = 0, lastRefresh = 0
const post = (op, data) => props.api('/api/debug/' + op, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
})

function queryDetailPower(c, { onlyMissing = false } = {}) {
  if (!canQueryPower(c)) return
  for (const r of c.power_channels || []) {
    const k = capKey(c, r)
    if (onlyMissing && powerStates.value[k]) continue
    queryPower(c, r, { silent: true })
  }
}
function openDetail(c) { detailCard.value = c; queryDetailPower(c) }
function cardName(c) { return displayDeviceName(c?.name, c?.device_id, true) }
const powerStates = ref({})
const powerBusy = ref({})
const capKey = (c, r) => String(c?.device_id || '') + '|' + String(r?.resource_id || '')
const canControlPower = c => !!(c && !c.masked && c.device_id && (c.owns_device || props.admin))
const powerBusyOther = c => !!(c && c.state === 'GRANTED' && !c.owned)
const canQueryPower = c => canControlPower(c)
const writablePower = r => !!(r && r.kind === 'powercom' && r.access !== 'read_only' && r.role !== 'board_id')
const canOperatePower = (c, r) => canQueryPower(c) && writablePower(r) && !powerBusyOther(c)
function powerHint(c, r) {
  if (!c || c.masked) return ''
  if (!canControlPower(c)) return '仅设备所有者或管理员可操作'
  if (powerBusyOther(c)) return '设备使用中，仅租约持有人可操作'
  if (!writablePower(r)) return '只读通道'
  return ''
}
async function queryPower(c, r, { silent = false } = {}) {
  if (!canQueryPower(c) || !r || r.kind !== 'powercom') return
  const k = capKey(c, r)
  const cur = powerStates.value[k] || {}
  if (cur.loading) return
  powerStates.value = { ...powerStates.value, [k]: { ...cur, loading: true } }
  try {
    const out = await post('power', { device_id: c.device_id, resource_id: r.resource_id, action: 'power_query' })
    if (out && out.ok === false) throw new Error(out.message || out.code || '查询失败')
    powerStates.value = { ...powerStates.value, [k]: { loading: false, state: out?.state || cur.state || '', error: '', at: Date.now() } }
  } catch (e) {
    powerStates.value = { ...powerStates.value, [k]: { loading: false, state: cur.state || '', error: String(e.message || e) } }
    if (!silent) ElMessage.error('电源状态查询失败：' + String(e.message || e))
  }
}
async function operatePower(c, r, action) {
  if (!canOperatePower(c, r)) { ElMessage.warning(powerHint(c, r) || '当前不可操作电源'); return }
  const k = capKey(c, r)
  if (powerBusy.value[k]) return
  const label = resourceLabel(r)
  if (action === 'power_cycle' || action === 'power_off') {
    try {
      await ElMessageBox.confirm(
        action === 'power_cycle' ? `确定对 ${label} 执行重启？` : `确定关闭 ${label} 电源？`,
        action === 'power_cycle' ? '重启确认' : '关机确认',
        { type: 'warning', confirmButtonText: action === 'power_cycle' ? '重启' : '关闭', cancelButtonText: '取消' },
      )
    } catch { return }
  }
  powerBusy.value = { ...powerBusy.value, [k]: true }
  try {
    const out = await post('power', { device_id: c.device_id, resource_id: r.resource_id, action, confirm: true })
    if (out && out.ok === false) throw new Error(out.message || out.code || '操作失败')
    const cur = powerStates.value[k] || {}
    powerStates.value = { ...powerStates.value, [k]: { ...cur, loading: false, state: out?.state || cur.state || '', error: '', at: Date.now() } }
    ElMessage.success(action === 'power_on' ? '已开' : action === 'power_off' ? '已关' : '已重启')
    if (!out?.state) queryPower(c, r, { silent: true })
  } catch (e) {
    ElMessage.error('电源操作失败：' + String(e.message || e))
  } finally {
    powerBusy.value = { ...powerBusy.value, [k]: false }
  }
}
async function openSerialConsole(c, r) {
  if (!r || r.kind !== 'tcp-com' || !r.node_id) { ElMessage.warning('该串口缺少节点信息'); return }
  const win = window.open('about:blank', '_blank')
  try {
    const q = new URLSearchParams({ node_id: r.node_id })
    if (r.slot != null) q.set('slot', r.slot)
    const res = await props.api('/api/comres/console-url?' + q.toString())
    if (!res || !res.url) throw new Error('节点未返回控制台地址')
    if (win) win.location.href = res.url
    else window.open(res.url, '_blank')
  } catch (e) {
    if (win) win.close()
    ElMessage.error('打开浏览器串口失败：' + String(e.message || e))
  }
}
async function copyLeaseId(id) {
  try {
    await navigator.clipboard.writeText(id)
    ElMessage.success('已复制完整租约编号')
  } catch { ElMessage.warning('请手动复制租约编号') }
}

function reset() {
  advanced.value = false
  ids.value = []
  nodes.value = options.value.length === 1 ? [options.value[0].id] : []
  notes.value = {}
  board.value = {}
  search.value = ''
  conflict.value = null
  error.value = ''
  createShare.value = { share_scope: 'shared', allowed_emails: [], allowed_agent_labels: [] }
  createAgentInfo.value = {}
  createAgentSeen.value = new Set()
  createAgentAuto.value = new Set()
}

function normalizeAllowedEmails(list) {
  const out = []
  for (const item of (list || [])) {
    const email = String(item || '').trim().toLowerCase()
    if (email && !out.includes(email)) out.push(email)
  }
  return out
}

async function loadContacts() {
  try { contacts.value = await props.api('/api/contacts') }
  catch { contacts.value = [] }
}

async function fetchAgentInfo(emails) {
  if (!emails.length) return {}
  const r = await props.api('/api/principals/agent-options', {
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
  try { info = await fetchAgentInfo(normalized) } catch { info = {} }
  if (isStale && isStale()) return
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
    if (removedLabels.has(s) && !offered.has(s)) continue
    push(s)
  }
  for (const label of auto) push(label)
  setLabels(merged)
  autoRef.value = auto
  seenRef.value = offered
}

let createAgentSeq = 0
watch(
  [() => createShare.value.allowed_emails, () => createShare.value.share_scope],
  async ([emails, scope]) => {
    if (scope !== 'restricted') { createAgentSeq += 1; return }
    const seq = ++createAgentSeq
    await refreshAllowedAgents({
      emails, infoRef: createAgentInfo, seenRef: createAgentSeen, autoRef: createAgentAuto,
      getLabels: () => createShare.value.allowed_agent_labels,
      setLabels: (v) => { createShare.value.allowed_agent_labels = v },
      isStale: () => seq !== createAgentSeq,
    })
  },
  { deep: true },
)

let editAgentSeq = 0
watch(
  [() => editor.value?.changes?.allowed_emails, () => editor.value?.changes?.share_scope],
  async ([emails, scope]) => {
    if (!editor.value || scope !== 'restricted') { editAgentSeq += 1; return }
    const seq = ++editAgentSeq
    await refreshAllowedAgents({
      emails, infoRef: editAgentInfo, seenRef: editAgentSeen, autoRef: editAgentAuto,
      getLabels: () => editor.value?.changes?.allowed_agent_labels || [],
      setLabels: (v) => { if (editor.value) editor.value.changes.allowed_agent_labels = v },
      isStale: () => seq !== editAgentSeq,
    })
  },
  { deep: true },
)

function canApplyShared(c) {
  return !!(c && c.state === 'IDLE' && c.can_apply && !c.owns_device)
}

function toggle(r, checked) {
  if (busy.value || locked(r)) return
  if (checked) ids.value.push(r.resource_id)
  else ids.value = ids.value.filter(id => id !== r.resource_id)
}
function selectNodes(next) {
  const removed = picked.value.filter(r => !next.includes(r.node_id))
  if (removed.length && !window.confirm('将取消选择 ' + removed.map(resourceLabel).join('、') + '，继续吗？')) return
  nodes.value = next.slice(0, 2)
  ids.value = picked.value.filter(r => nodes.value.includes(r.node_id)).map(r => r.resource_id)
  search.value = ''
}

async function refresh() {
  const current = ++version
  refreshing = true
  try {
    const data = await props.api('/api/debug/resources')
    if (current !== version) return
    heartbeatSeconds = data.heartbeat_seconds || 0
    const catalog = parseCatalog(data)
    uniqueBind.value = catalog.unique
    bound.value = catalog.bound
    const available = new Set(catalog.available.map(r => r.resource_id))
    const lost = picked.value.filter(r => !available.has(r.resource_id))
    resources.value = catalog.available
    if (lost.length) {
      error.value = '资源已变化，请重新选择 ' + lost.map(resourceLabel).join('、')
      ids.value = ids.value.filter(id => available.has(id))
    }
    nodes.value = nodes.value.filter(id => options.value.some(o => o.id === id))
    if (!nodes.value.length && options.value.length === 1) nodes.value = [options.value[0].id]
    cards.value = (data.cards || []).map(c => ({ ...c, until: Date.now() + c.remaining_seconds * 1000 }))
    if (detailCard.value) {
      const fresh = cards.value.find(c => c.device_id === detailCard.value.device_id)
      detailCard.value = fresh && !fresh.masked ? fresh : null
      if (detailCard.value) queryDetailPower(detailCard.value, { onlyMissing: true })
    }
    if (instruction.value && !cards.value.some(matchesInstruction)) instruction.value = null
    if (retry.value && !cards.value.some(c => c.device_id === retry.value.id && c.state === 'IDLE')) {
      retry.value = null
      error.value = ''
    }
    lastRefresh = Date.now()
  } catch (e) {
    if (current === version) { lastRefresh = Date.now(); error.value = e.message }
  } finally {
    if (current === version) refreshing = false
  }
}

function start() {
  reset()
  manual.value = false
  creating.value = true
  loadContacts()
}
function back() {
  creating.value = false
  reset()
}
const filter = ref('all'), keyword = ref(props.initialSearch || ''), editor = ref(null)
const idle = computed(() => cards.value.filter(c => c.state === 'IDLE').length)
const visible = computed(() => cards.value.filter(c => {
  if (filter.value !== 'all' && c.state !== filter.value) return false
  const values = [c.name, c.masked ? '' : c.device_id, c.product, c.purpose, ...channels(c).flatMap(r => [r.key, r.node_name, r.note])]
  return values.join(' ').toLowerCase().includes(keyword.value.trim().toLowerCase())
}))
function availableChannels(c) {
  return channels(c).map(r => liveChannel(r, pool.value) || (!uniqueBind.value ? liveChannel(r, resources.value) : null))
}
function canReuse(c) {
  return canReuseCard(c, resources.value, bound.value, uniqueBind.value)
}
function reuseBound(row) {
  const card = locateBoundCard(cards.value, row)
  if (!card) {
    error.value = bindingHint(row, cards.value)
    return
  }
  creating.value = false
  reset()
  filter.value = 'all'
  keyword.value = ''
  cardFocus.value = card.device_id
  focus.value = card.lease_id || ''
}
function dateText(value) {
  return new Date(value).toLocaleString('zh-CN', { year:'numeric', month:'2-digit', day:'2-digit',
    hour:'2-digit', minute:'2-digit', hour12:false })
}
async function copyId(c) {
  try {
    await navigator.clipboard.writeText(c.device_id)
    ElMessage.success('已复制设备 ID')
  } catch { ElMessage.warning('请选中卡片上的设备 ID 手动复制') }
}
function edit(c) {
  const rows = channels(c)
  const bind = uniqueBind.value && canEditBinding(c, props.admin)
  const candidates = [...resources.value, ...bound.value.filter(r =>
    r.identity_changed && r.device_id === c.device_id && r.state !== 'CONFLICT')]
    .filter(r => c.source !== 'node' || r.node_id === rows[0]?.node_id)
  editor.value = {
    id: c.device_id, card: c, bind, kind: '', search: '', original: rows.map(r => r.resource_id),
    ids: rows.map(r => r.resource_id),
    pool: bind ? editPool(rows, candidates) : rows,
    board: Object.fromEntries(rows.filter(r => r.access === 'read_only' || r.role === 'board_id').map(r => [r.resource_id, true])),
    changes: {
      name: c.name, purpose: c.purpose, product: c.product, instructions: c.instructions,
      labels: Object.fromEntries(rows.map(r => [r.resource_id, r.note || ''])),
      ...shareFields(c),
    },
  }
  editAgentInfo.value = {}
  editAgentSeen.value = new Set()
  editAgentAuto.value = new Set()
  loadContacts()
}
const visibleEditorRows = computed(() => {
  const current = editor.value
  return current ? filterEditPool(current.pool, current.kind, current.search) : []
})

const occupiedPower = computed(() => {
  const current = editor.value
  if (!current?.bind) return []
  const others = otherBoundPower(channels(current.card), bound.value, current.id)
  return filterEditPool(others, current.kind, current.search)
})

function editorRows() {
  return editor.value.pool.filter(r => editor.value.ids.includes(r.resource_id))
}
function editorLocked(r) {
  return resourceLocked(r, editorRows(), editor.value.ids)
}
function toggleEdit(r, checked) {
  if (busy.value || editorLocked(r)) return
  if (checked) {
    if (!editor.value.ids.includes(r.resource_id)) editor.value.ids.push(r.resource_id)
    if (editor.value.changes.labels[r.resource_id] == null) editor.value.changes.labels[r.resource_id] = r.note || ''
  } else editor.value.ids = editor.value.ids.filter(id => id !== r.resource_id)
}
async function save() {
  const current = editor.value
  const selected = editorRows()
  const changed = current.bind && (idsChanged(current.original, current.ids) ||
    selected.some(r => r.kind === 'powercom' && !!current.board[r.resource_id] !== (r.role === 'board_id' || r.access === 'read_only')))
  if (current.bind && (!selected.length || selected.length > 19 || powerCount(selected) > 3)) {
    error.value = selected.length ? '最多 19 项资源，其中电源最多 3 路' : '请至少保留一项资源'
    return
  }
  if (changed) {
    const added = selected.filter(r => !current.original.includes(r.resource_id)).map(resourceLabel)
    const removed = current.card && channels(current.card).filter(r => !current.ids.includes(r.resource_id)).map(resourceLabel)
    try {
      await ElMessageBox.confirm(
        ['将更新该设备绑定的资源。',
          added.length ? '新增 ' + added.join('、') : '',
          removed.length ? '移除 ' + removed.join('、') : '',
          '请确认接线、通道角色和板号只读设置。确定继续？'].filter(Boolean).join(' '),
        '确认变更绑定资源', { type: 'warning', confirmButtonText: '确认变更' })
    } catch { return }
  }
  const labels = labelsFor(current.bind ? current.ids : current.original, current.changes.labels)
  const payload = deviceEditPayload(current.id, { ...current.changes, labels }, changed ? {
    resource_ids: current.ids, roles: rolesFor(selected, current.board),
  } : null)
  await operate('device_edit', payload, '设备信息已更新')
  if (!error.value) editor.value = null
}
async function extendDevice(c, days) {
  await operate('device_extend', { device_id:c.device_id, minutes:days * 1440 }, '设备保留期限已延长 ' + days + ' 天')
}
async function forget(c) {
  const affected = channels(c).map(r => [r.node_name, r.key].filter(Boolean).join(' · ')).join('、')
  const scope = c.owns_device ? '删除虚拟设备' : '管理员删除其他账号的虚拟设备'
  try {
    await ElMessageBox.confirm(
      [c.name, c.device_id, affected, '仅删除这份配置，保留历史记录和其他设备的绑定。原 ID 将无法再次申请。'].join('\n'),
      scope, { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消',
        customStyle: { whiteSpace: 'pre-line' } })
  }
  catch { return }
  await operate('device_delete', {device_id:c.device_id, confirm:true}, '已删除虚拟设备')
}

async function operate(op, data, msg) {
  if (busy.value) return
  busy.value = true
  retry.value = null
  version++
  refreshing = false
  error.value = ''
  conflict.value = null
  try {
    const result = await post(op, data)
    if (op === 'invite') {
      if (!open.value) return
      filter.value = 'all'
      instruction.value = { deviceId: data.device_id, until: Date.parse(result.expires_at), text: claimInstruction(result) }
      await copyText()
    }
    if (op === 'apply') {
      filter.value = 'all'; keyword.value = ''
      focus.value = result.lease.lease_id
      back()
    }
    if (result.state === 'RELEASING') ElMessage.warning((msg || '操作已提交') + '，等待端侧确认（RELEASING），可在资源调度的「异常/待修复」查看')
    else if (op !== 'invite') ElMessage.success(msg + (result.state ? '（' + result.state + '）' : ''))
    await refresh()
  } catch (e) {
    error.value = e.message
    conflict.value = e.detail
    const hint = conflictBindingHint(e.detail, bound.value, cards.value)
    if (hint) error.value = (error.value ? error.value + ' · ' : '') + hint
    if (op === 'invite' || op === 'apply' || op === 'device_edit') {
      if (e.code === 'PORT_BUSY' && data.device_id) {
        retry.value = { id: data.device_id, op, target: idleTcpTarget(resources.value, e.detail) }
      }
      await refresh()
      const match = cards.value.find(c => data.request_id && c.request_id === data.request_id)
      if (match && match.state === 'GRANTED') {
        focus.value = match.lease_id
        back()
        ElMessage.success('已核对创建结果')
      }
    }
  } finally { busy.value = false }
}
async function acquire(c, op, force = false) {
  const data = { device_id: c.device_id }
  if (force) {
    const attempt = retry.value
    if (!attempt?.target || attempt.id !== c.device_id || attempt.op !== op) return
    try {
      await ElMessageBox.confirm(
        `断开 ${attempt.target.node_name || attempt.target.node_id} 的 ${attempt.target.key} 上所有空闲 TCP 连接并重试？已有终端将失去连接。${op === 'invite' ? '将使用你的配额短暂申请，再转为等待认领。' : ''}`,
        '确认断开空闲连接', { type: 'warning', confirmButtonText: '断开并重试' })
    } catch { return }
    if (retry.value !== attempt) return
    if (!idleTcpTarget(availableChannels(c).filter(Boolean), conflict.value)) return
    Object.assign(data, { force_tcp_resource_id: attempt.target.resource_id, confirm: true })
  }
  await operate(op, data, '已申请')
}
async function copyText() {
  manual.value = false
  try {
    await navigator.clipboard.writeText(instruction.value.text)
    ElMessage.success('已复制给 Agent，请在到期前接入')
  } catch {
    manual.value = true
    ElMessage.warning('浏览器未允许复制，请手动复制下方接入指令')
  }
}
const idleTarget = computed(() => idleTcpTarget(picked.value, conflict.value))
async function confirmDisconnect() {
  const target = idleTarget.value
  if (!target || busy.value) return
  try {
    await ElMessageBox.confirm(
      `断开 ${target.node_name || target.node_id} 的 ${target.key} 上所有空闲 TCP 连接并重新申请？已有终端将失去连接。`,
      '确认断开空闲连接', { type: 'warning', confirmButtonText: '断开并申请', cancelButtonText: '取消' })
  } catch { return }
  if (idleTarget.value?.resource_id === target.resource_id) create(target.resource_id)
}
function create(forceId) {
  if (!picked.value.length || picked.value.length > 19) return
  const id = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-')
  const payload = creationPayload(picked.value, notes.value, board.value, id, createShare.value)
  if (forceId && forceId === idleTarget.value?.resource_id) {
    Object.assign(payload, { force_tcp_resource_id: forceId, confirm: true })
  }
  operate('apply', payload, '已创建虚拟设备')
}
function matchesInstruction(c) {
  const item = instruction.value
  if (!item) return false
  if (item.deviceId) return c.can_copy_invitation && item.deviceId === c.device_id
  return c.owned && c.origin === 'web' && c.state === 'GRANTED' && item.id === c.lease_id
}
async function copy(c) {
  if (busy.value) return
  busy.value = true
  manual.value = false
  error.value = ''
  try {
    if (c.can_copy_invitation) {
      instruction.value = null
      const data = await post('copy_invitation', { device_id: c.device_id })
      if (!open.value) return
      instruction.value = { deviceId: c.device_id, until: Date.parse(data.expires_at), text: claimInstruction(data) }
    } else if (!matchesInstruction(c) || instruction.value.until <= Date.now()) {
      const data = await post('handoff', { lease_id: c.lease_id })
      if (!open.value) return
      instruction.value = { id: c.lease_id, until: Date.parse(data.expires_at + 'Z'),
        text: '请用同账号的 quamm-tres 在 ' + data.expires_at + 'Z 前执行 res_debug_accept(lease_id="' +
          c.lease_id + '", code="' + data.code + '")，按返回间隔 res_heartbeat，需要时 res_renew，结束后 res_release。保留设备配置可另调 res_debug_device_renew(device_id="' + c.device_id + '", extra_minutes=4320)。' }
    }
    await copyText()
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}
async function manage(op, c) {
  if (!c?.lease_id) {
    ElMessage.error('缺少租约编号，请刷新后再操作')
    return
  }
  const data = { lease_id: c.lease_id }
  try {
    if (op === 'release') await ElMessageBox.confirm(c.shared ? '将释放本次借用的串口和电源，设备配置归原所有者。确定继续？' : '将释放整组串口和电源。保留期内可按原设备 ID 重新申请，确定继续？', c.name)
    if (op === 'revoke' || op === 'release_reservation') {
      if (!props.admin) {
        ElMessage.warning(c.state === 'RESERVED' ? '仅管理员可释放预留' : '仅管理员可紧急回收')
        return
      }
      const { value } = await ElMessageBox.prompt(debugLeaseConfirmText(c), c.state === 'RESERVED' ? '释放预留' : '紧急回收', {
        confirmButtonText: c.state === 'RESERVED' ? '释放预留' : '紧急回收',
        cancelButtonText: '取消',
        inputValidator: v => !!v?.trim() && v.length <= 80 || '请输入 1 至 80 个字符',
        customStyle: { whiteSpace: 'pre-line' },
      })
      Object.assign(data, { device_id: c.device_id, reason: value, confirm: true })
    }
    const actual = op === 'release_reservation' ? 'revoke' : op
    await operate(actual, data, { release: '已释放', revoke: c.state === 'RESERVED' ? '预留已释放' : '已回收', renew: '已续租' }[actual])
  } catch { /* cancelled */ }
}
async function cancelReservation(c) {
  if (c.can_cancel_invitation) {
    try {
      await ElMessageBox.confirm(debugLeaseConfirmText(c) + '\n取消后该邀请立即失效。', '取消邀请', {
        confirmButtonText: '取消邀请', cancelButtonText: '返回', customStyle: { whiteSpace: 'pre-line' },
      })
    } catch { return }
    await operate('cancel_invitation', { device_id: c.device_id, lease_id: c.lease_id }, '已取消邀请')
    return
  }
  await manage('release_reservation', c)
}
onMounted(() => {
  refresh()
  timer = setInterval(() => {
    now.value = Date.now()
    if (instruction.value?.until <= now.value) instruction.value = null
    if (document.hidden || busy.value || refreshing) return
    if (now.value - lastRefresh > (open.value ? 15000 : 60000)) refresh()
    if (heartbeatSeconds && now.value - lastBeat >= heartbeatSeconds * 500) {
      lastBeat = now.value
      for (const c of cards.value) {
        if (c.owned && c.state === 'GRANTED' && c.origin === 'web') {
          post('heartbeat', { lease_id: c.lease_id }).catch(() => { lastRefresh = 0 })
        }
      }
    }
  }, 1000)
})
onUnmounted(() => { open.value = false; clearInterval(timer); version++ })
</script>

<template>
  <el-card v-if="!detail" shadow="hover" class="cat-card" tabindex="0" role="button" @click="emit('open')" @keydown.enter="emit('open')">
    <div class="spread"><strong>虚拟设备</strong><el-tag size="small" type="info">共 {{ cards.length }}</el-tag></div>
    <div class="row tags">
      <el-tag size="small" type="success">未占用 {{ idle }}</el-tag>
      <el-tag size="small" type="warning">占用 {{ cards.filter(c => c.state === 'GRANTED').length }}</el-tag>
      <el-tag size="small" type="warning">等待接入 {{ waiting }}</el-tag>
    </div>
  </el-card>
  <section v-else>
    <div class="row">
      <el-button size="small" @click="emit('back')">返回概况</el-button>
      <h2 style="margin:0">虚拟设备</h2>
      <el-tag type="info" size="small">共 {{ cards.length }} 台</el-tag>
      <el-button type="primary" style="margin-left:auto" @click="start" :disabled="busy">＋ 创建虚拟设备</el-button>
    </div>
    <el-alert v-if="error && !creating && !editor" type="error" :title="error" @close="error = ''" />
    <el-dialog v-model="creating" title="创建虚拟设备" @closed="back" width="min(800px, 95vw)" top="6vh" class="debug-device-dialog" append-to-body
    :close-on-click-modal="false" :close-on-press-escape="!busy" :show-close="!busy">
    <el-button v-if="creating && error && idleTarget" :disabled="busy" type="warning" @click="confirmDisconnect">
      断开 {{ idleTarget.key }} 空闲 TCP 连接并重试
    </el-button>
    <el-alert v-if="error" type="error" :title="error" @close="error = ''" show-icon />
    <template v-if="creating">
      <p>创建后立即占用 30 分钟，设备配置保留 72 小时。释放后可用原 ID 重新申请。</p>
      <div class="row selector">
        <strong v-if="options.length === 1">{{ options[0].name }}</strong>
        <el-select v-else :model-value="nodes" :disabled="busy" multiple filterable :multiple-limit="2" placeholder="选择 1–2 个节点，可搜索名称或 IP"
          aria-label="选择节点" @update:model-value="selectNodes">
          <el-option v-for="o in options" :key="o.id" :value="o.id" :label="o.name">
            {{ o.name }} · {{ o.serial }} 串口 / {{ o.power }} 电源
          </el-option>
        </el-select>
        <el-button v-if="powers" text :disabled="busy" @click="advanced = !advanced">{{ advanced ? '收起设置' : '电源设置' }}</el-button>
        <el-button :disabled="busy" @click="refresh">刷新</el-button>
      </div>
      <el-input v-if="resources.filter(r => nodes.includes(r.node_id)).length > 10" v-model="search" clearable placeholder="搜索串口、控制器或通道" />
      <div class="list">
        <p v-if="!options.length">暂无可选节点，请检查节点在线状态及空闲共享资源。</p>
        <p v-else-if="!nodes.length">先选择一个节点，需要跨节点时可再选一个。</p>
        <p v-else-if="!groups.length">没有匹配的资源</p>
        <section v-for="g in groups" :key="g.key">
          <h4>{{ g.title }}</h4>
          <div v-for="r in g.rows" :key="r.resource_id" class="resource" :class="{ conflict: failed(r) }">
            <el-checkbox :model-value="ids.includes(r.resource_id)" @change="checked => toggle(r, checked)" :disabled="locked(r) || busy">
              {{ r.kind === 'powercom' ? 'CH' + r.channel : r.key }} <small>{{ r.baud || r.label }}</small>
            </el-checkbox>
            <template v-if="ids.includes(r.resource_id)">
              <el-checkbox :disabled="busy" v-if="r.kind === 'powercom' && (advanced || board[r.resource_id])" v-model="board[r.resource_id]" title="禁止写入该通道">板号只读</el-checkbox>
              <el-input :disabled="busy" v-model="notes[r.resource_id]" maxlength="80" placeholder="备注（可选）" clearable />
            </template>
          </div>
        </section>
        <details v-if="bound.length" class="bound">
          <summary>已绑定资源 {{ bound.length }}</summary>
          <div v-for="r in bound" :key="r.resource_id" class="resource">
            <span>{{ resourceLabel(r) }}</span>
            <small>{{ bindingHint(r, cards) }}{{ r.state ? ' · ' + (state[r.state] || r.state) : '' }}</small>
            <el-button v-if="locateBoundCard(cards, r)" link type="primary" :disabled="busy" @click="reuseBound(r)">
              {{ r.can_apply ? '查看并复用' : '查看设备' }}
            </el-button>
          </div>
        </details>
      </div>
      <el-form label-position="top" class="share-form">
        <el-form-item label="共享方式">
          <el-radio-group v-model="createShare.share_scope">
            <el-radio value="shared">公共（任何人可申请）</el-radio>
            <el-radio value="private">个人独享（仅自己）</el-radio>
            <el-radio value="restricted">指定名单</el-radio>
          </el-radio-group>
        </el-form-item>
        <template v-if="createShare.share_scope === 'restricted'">
          <el-form-item label="允许用户">
            <el-select v-model="createShare.allowed_emails" multiple filterable allow-create
              default-first-option placeholder="选择或输入邮箱，回车添加" style="width: 100%">
              <el-option v-for="c in contacts" :key="c.email" :label="c.email" :value="c.email" />
            </el-select>
          </el-form-item>
          <el-form-item label="允许 Agent">
            <el-select v-model="createShare.allowed_agent_labels" multiple filterable allow-create
              default-first-option
              :placeholder="createAgentOptions.length ? '按所选用户的有效凭据勾选，或手动输入' : '所选用户暂无有效凭据，可手动输入 Agent 名'"
              style="width: 100%">
              <el-option v-for="a in createAgentOptions" :key="a" :label="a" :value="a" />
            </el-select>
            <div class="form-hint">根据所选用户的有效 token 自动列出；只有一个 Agent 时已自动填入。</div>
          </el-form-item>
        </template>
      </el-form>
      <div class="spread bottom">
        <span>已选 {{ picked.length - powers }} 路串口 · {{ powers }} / 3 路电源{{ picked.length >= 19 ? '（已达上限）' : '' }}</span>
        <div><el-button :disabled="busy" @click="back">取消</el-button>
        <el-button type="primary" :disabled="!picked.length" :loading="busy" @click="create">创建</el-button></div>
      </div>
    </template>
    </el-dialog>
    <div class="spread">
      <el-tabs v-model="filter" class="device-tabs">
        <el-tab-pane name="all" :label="'全部 (' + cards.length + ')'" />
        <el-tab-pane name="GRANTED" label="使用中" />
        <el-tab-pane name="IDLE" label="未占用" />
        <el-tab-pane name="RESERVED" label="等待接入" />
      </el-tabs>
      <el-input v-model="keyword" clearable placeholder="搜索设备 ID / 名称 / 节点 / 通道" style="max-width:320px" />
    </div>
    <el-empty v-if="!visible.length" description="暂无匹配的虚拟设备" :image-size="70" />
    <div class="devices">
      <article v-for="c in visible" :key="c.device_id" :class="{ focus: (!!focus && c.lease_id === focus) || (!!cardFocus && c.device_id === cardFocus) }">
          <div class="card-head">
            <EntityName class="card-name" :name="c.name" :device-id="c.device_id" virtual link @open="openDetail(c)" />
            <el-tag size="small" :type="c.state === 'GRANTED' ? 'warning' : c.state === 'IDLE' ? 'success' : 'info'">{{ state[c.state] }}</el-tag>
          </div>
          <div v-if="!c.masked" class="card-id-row">
            <EntityId :id="c.device_id" kind="device" link @open="openDetail(c)" />
            <el-button type="primary" link size="small" @click="copyId(c)">复制 ID</el-button>
          </div>
          <div v-if="c.lease_id && !c.masked" class="card-lease-row">
            <span class="card-lease-label">租约</span>
            <EntityId :id="c.lease_id" kind="lease" />
          </div>
          <div class="card-body">
            <p v-if="c.product || c.purpose && c.purpose !== c.name" class="card-purpose"
               :title="[c.product, c.purpose !== c.name ? c.purpose : ''].filter(Boolean).join(' · ')">{{ [c.product, c.purpose !== c.name ? c.purpose : ''].filter(Boolean).join(' · ') }}</p>
            <div v-if="c.device_expires_at" class="time">{{ Date.parse(c.device_expires_at) > now ? '设备保留至 ' + dateText(c.device_expires_at) : '配置已到期，当前租约仍有效' }}</div>
            <div v-if="c.state === 'GRANTED'" class="time">租约到期于 {{ dateText(c.until) }}</div>
            <div v-if="c.state === 'RESERVED'" class="time">剩余认领时间 {{ left(c) }} 分钟</div>
            <p v-if="c.shared && c.state === 'GRANTED'">{{ c.owns_device ? '已借出，释放后可再次使用' : '借用中，设备配置归原所有者' }}</p>
            <p v-if="c.can_cancel_invitation">接收方使用自己的凭据认领，仅获得本次租约。</p>
            <p v-else-if="c.state === 'RESERVED'">等待认领的预留会占用串口和电源，到期或释放前本机打开对应通道会提示 DEBUG_RESERVED。</p>
            <p v-if="c.masked">DeskSerialHub · 等待指定 Agent 接入</p>
            <p v-else>{{ c.source === 'node' ? 'DeskSerialHub' : 'TRES' }} · {{ c.serial_channels.length }} 路串口 · {{ c.power_channels.length }} 路电源 · {{ shareScopeText(c.share_scope) }}</p>
            <details v-if="!c.masked"><summary>资源详情</summary>
              <p v-if="c.instructions" style="white-space:pre-wrap">{{ c.instructions }}</p>
              <p v-for="r in channels(c)" :key="r.resource_id">{{ resourceLabel(r) }} {{ r.baud }}
                {{ r.note || (r.label !== r.key ? r.label : '') }} {{ r.access === 'read_only' ? '只读' : '' }}
                {{ r.capabilities?.modem?.protocols?.join(' / ') }}</p>
            </details>
          </div>
          <div v-if="!c.masked" class="row tags card-actions">
            <el-button v-if="c.can_copy_invitation" type="primary" :disabled="busy || !left(c)" @click="copy(c)">复制给 Agent</el-button>
            <el-button v-if="c.can_cancel_invitation" :disabled="busy" @click="cancelReservation(c)">取消邀请</el-button>
            <el-button v-else-if="c.can_release_reservation" type="warning" :disabled="busy" @click="cancelReservation(c)">释放预留</el-button>
            <el-tooltip v-else-if="c.state === 'RESERVED' && !admin" content="仅管理员可释放该预留" placement="top">
              <el-button disabled>释放预留</el-button>
            </el-tooltip>
            <template v-if="canApplyShared(c)">
              <el-button :disabled="busy || !canReuse(c)" @click="acquire(c,'apply')">自己申请</el-button>
              <el-button v-if="retry?.id === c.device_id && retry.target" type="danger" plain
                :disabled="busy || !canReuse(c)" @click="acquire(c,retry.op,true)">断开 {{ retry.target.key }} 空闲 TCP 并重试</el-button>
            </template>
            <template v-if="c.owned && c.state === 'IDLE'">
              <el-button type="primary" :disabled="busy || !canReuse(c)" @click="acquire(c,'invite')">复制给 Agent</el-button>
              <el-button :disabled="busy || !canReuse(c)" @click="acquire(c,'apply')">自己申请</el-button>
              <el-button v-if="retry?.id === c.device_id && retry.target" type="danger" plain
                :disabled="busy || !canReuse(c)" @click="acquire(c,retry.op,true)">断开 {{ retry.target.key }} 空闲 TCP 并重试</el-button>
              <small v-if="!canReuse(c)">{{ c.binding_conflict ? '存在历史重复绑定，请联系管理员核对接线' : '资源占用、离线或接线已变化' }}</small>
            </template>
            <template v-if="c.owned && c.state === 'GRANTED'">
              <el-button v-if="c.origin === 'web'" type="primary" :disabled="busy" @click="copy(c)">交给同账号 Agent</el-button>
              <el-button :disabled="busy" @click="manage('renew',c)">续租 30 分钟</el-button>
              <el-button :disabled="busy" @click="manage('release',c)">释放租约</el-button>
            </template>
            <template v-if="c.owns_device && Date.parse(c.device_expires_at) > now && c.state !== 'RELEASING'">
              <el-dropdown :disabled="busy" @command="days => extendDevice(c, days)">
                <el-button>设备续期 ▾</el-button>
                <template #dropdown><el-dropdown-menu>
                  <el-dropdown-item v-for="days in [1, 3, 7]" :key="days" :command="days">延长 {{ days }} 天</el-dropdown-item>
                </el-dropdown-menu></template>
              </el-dropdown>
              <el-button v-if="!c.shared" link type="primary" :disabled="busy" @click="edit(c)">编辑</el-button>
            </template>
            <el-button v-if="canEditBinding(c, admin) && !c.owns_device" link type="primary" :disabled="busy" @click="edit(c)">编辑</el-button>
            <el-button v-if="canEditBinding(c, admin) && Date.parse(c.device_expires_at) > now"
              link type="danger" :disabled="busy" @click="forget(c)">删除</el-button>
            <el-dropdown v-if="!['RELEASING','IDLE','RESERVED'].includes(c.state) && admin" @command="op => manage(op,c)">
              <el-button text :disabled="busy">更多</el-button>
              <template #dropdown><el-dropdown-menu>
                <el-dropdown-item v-if="admin" command="revoke">紧急回收</el-dropdown-item>
              </el-dropdown-menu></template>
            </el-dropdown>
            <el-tooltip v-else-if="!['RELEASING','IDLE','RESERVED'].includes(c.state) && !admin && c.state === 'GRANTED' && !c.owned" content="仅管理员可紧急回收" placement="top">
              <el-button text disabled>紧急回收</el-button>
            </el-tooltip>
          </div>
          <el-input v-if="manual && matchesInstruction(c)" type="textarea" readonly :rows="4"
            :model-value="instruction.text" @focus="e => e.target.select()" />
      </article>
    </div>
    <el-dialog :model-value="!!detailCard" :title="detailCard ? '虚拟设备 · ' + cardName(detailCard) : '虚拟设备'"
      width="min(960px,95vw)" append-to-body @close="detailCard = null" class="vdev-detail-dialog">
      <div v-if="detailCard" class="vdev-detail">
        <div class="vdev-detail-head">
          <EntityName :name="detailCard.name" :device-id="detailCard.device_id" virtual />
          <el-tag size="small" :type="detailCard.state === 'GRANTED' ? 'warning' : detailCard.state === 'IDLE' ? 'success' : 'info'">{{ state[detailCard.state] || detailCard.state }}</el-tag>
          <el-tag size="small" type="info" effect="plain">{{ detailCard.source === 'node' ? 'DeskSerialHub' : 'TRES' }}</el-tag>
          <span class="vdev-detail-id">
            <EntityId :id="detailCard.device_id" kind="device" />
            <el-button type="primary" link size="small" @click="copyId(detailCard)">复制 ID</el-button>
          </span>
        </div>
        <h4>指纹</h4>
        <el-descriptions :column="2" border size="small" class="vdev-desc">
          <el-descriptions-item label="设备 ID"><span class="kv-mono">{{ detailCard.device_id }}</span></el-descriptions-item>
          <el-descriptions-item label="名称">{{ cardName(detailCard) }}</el-descriptions-item>
          <el-descriptions-item label="来源">{{ detailCard.source === 'node' ? 'DeskSerialHub' : 'TRES' }}</el-descriptions-item>
          <el-descriptions-item label="产品">{{ detailCard.product || '—' }}</el-descriptions-item>
          <el-descriptions-item label="共享">{{ shareScopeText(detailCard.share_scope) }}</el-descriptions-item>
          <el-descriptions-item label="用途" :span="2">{{ detailCard.purpose || '—' }}</el-descriptions-item>
          <el-descriptions-item label="租约 ID">
            <EntityId v-if="detailCard.lease_id" :id="detailCard.lease_id" kind="lease" />
            <span v-else>—</span>
            <el-button v-if="detailCard.lease_id" type="primary" link size="small" @click="copyLeaseId(detailCard.lease_id)">复制</el-button>
          </el-descriptions-item>
          <el-descriptions-item label="租约到期">{{ detailCard.until ? dateText(new Date(detailCard.until).toISOString()) : '—' }}</el-descriptions-item>
        </el-descriptions>
        <h4>健康摘要</h4>
        <el-descriptions :column="3" border size="small" class="vdev-desc">
          <el-descriptions-item label="状态">{{ state[detailCard.state] || detailCard.state }}</el-descriptions-item>
          <el-descriptions-item label="串口">{{ detailCard.serial_channels?.length || 0 }} 路</el-descriptions-item>
          <el-descriptions-item label="电源">{{ detailCard.power_channels?.length || 0 }} 路</el-descriptions-item>
          <el-descriptions-item label="设备保留至">{{ detailCard.device_expires_at ? (Date.parse(detailCard.device_expires_at) > now ? dateText(detailCard.device_expires_at) : '配置已到期') : '—' }}</el-descriptions-item>
          <el-descriptions-item v-if="detailCard.state === 'RESERVED'" label="剩余认领">{{ left(detailCard) }} 分钟</el-descriptions-item>
          <el-descriptions-item label="绑定冲突">{{ detailCard.binding_conflict ? '存在历史重复绑定' : '无' }}</el-descriptions-item>
        </el-descriptions>
        <h4>能力（{{ channels(detailCard).length }} 项资源）</h4>
        <div v-if="channels(detailCard).length" class="vdev-caps">
          <DebugCapability v-for="r in channels(detailCard)" :key="r.resource_id" :channel="r" :card="detailCard"
            :state="powerStates[capKey(detailCard, r)]" :busy="!!powerBusy[capKey(detailCard, r)]"
            :can-query="canQueryPower(detailCard)" :operable="canOperatePower(detailCard, r)" :hint="powerHint(detailCard, r)"
            @power="operatePower(detailCard, r, $event)" @query="queryPower(detailCard, r)" @open="openSerialConsole(detailCard, r)" />
        </div>
        <p v-else class="vdev-empty">暂无已绑定资源</p>
        <template v-if="detailCard.instructions">
          <h4>接线与使用说明</h4>
          <p class="vdev-instructions">{{ detailCard.instructions }}</p>
        </template>
      </div>
      <template #footer>
        <el-button @click="detailCard = null">关闭</el-button>
        <template v-if="detailCard && !detailCard.masked">
          <el-button v-if="detailCard.can_copy_invitation" type="primary" :disabled="busy || !left(detailCard)" @click="copy(detailCard)">复制给 Agent</el-button>
          <el-button v-if="detailCard.owned && detailCard.state === 'IDLE'" type="primary" :disabled="busy || !canReuse(detailCard)" @click="acquire(detailCard,'invite')">复制给 Agent</el-button>
          <el-button v-if="detailCard.owned && detailCard.state === 'IDLE'" :disabled="busy || !canReuse(detailCard)" @click="acquire(detailCard,'apply')">自己申请</el-button>
          <el-button v-if="canApplyShared(detailCard)" :disabled="busy || !canReuse(detailCard)" @click="acquire(detailCard,'apply')">自己申请</el-button>
          <el-button v-if="detailCard.owned && detailCard.state === 'GRANTED'" type="primary" :disabled="busy" @click="copy(detailCard)">交给同账号 Agent</el-button>
          <el-button v-if="detailCard.owned && detailCard.state === 'GRANTED'" :disabled="busy" @click="manage('renew', detailCard)">续租 30 分钟</el-button>
          <el-button v-if="detailCard.owned && detailCard.state === 'GRANTED'" :disabled="busy" @click="manage('release', detailCard)">释放租约</el-button>
          <el-button v-if="detailCard.can_cancel_invitation" :disabled="busy" @click="cancelReservation(detailCard)">取消邀请</el-button>
          <el-button v-else-if="detailCard.can_release_reservation" type="warning" :disabled="busy" @click="cancelReservation(detailCard)">释放预留</el-button>
          <el-button v-else-if="admin && !['RELEASING','IDLE','RESERVED'].includes(detailCard.state)" type="danger" :disabled="busy" @click="manage('revoke', detailCard)">紧急回收</el-button>
          <el-button v-if="canEditBinding(detailCard, admin)" :disabled="busy" @click="edit(detailCard)">编辑</el-button>
        </template>
      </template>
    </el-dialog>
    <el-dialog :model-value="!!editor" title="编辑虚拟设备" :width="editor?.bind ? 'min(720px,95vw)' : 'min(540px,95vw)'" append-to-body
      @close="editor = null" :close-on-click-modal="false">
      <el-form v-if="editor" label-position="top" @submit.prevent="save">
        <el-alert v-if="error" :title="error" type="error" @close="error = ''" />
        <el-form-item label="设备名称" required><el-input v-model="editor.changes.name" maxlength="80"/></el-form-item>
        <el-form-item label="产品"><el-input v-model="editor.changes.product" maxlength="80"/></el-form-item>
        <el-form-item label="用途"><el-input v-model="editor.changes.purpose" maxlength="256"/></el-form-item>
        <el-form-item label="接线与使用说明"><el-input type="textarea" v-model="editor.changes.instructions" maxlength="1024"/></el-form-item>
        <el-form-item label="共享方式">
          <el-radio-group v-model="editor.changes.share_scope">
            <el-radio value="shared">公共（任何人可申请）</el-radio>
            <el-radio value="private">个人独享（仅自己）</el-radio>
            <el-radio value="restricted">指定名单</el-radio>
          </el-radio-group>
        </el-form-item>
        <template v-if="editor.changes.share_scope === 'restricted'">
          <el-form-item label="允许用户">
            <el-select v-model="editor.changes.allowed_emails" multiple filterable allow-create
              default-first-option placeholder="选择或输入邮箱，回车添加" style="width: 100%">
              <el-option v-for="c in contacts" :key="c.email" :label="c.email" :value="c.email" />
            </el-select>
          </el-form-item>
          <el-form-item label="允许 Agent">
            <el-select v-model="editor.changes.allowed_agent_labels" multiple filterable allow-create
              default-first-option
              :placeholder="editAgentOptions.length ? '按所选用户的有效凭据勾选，或手动输入' : '所选用户暂无有效凭据，可手动输入 Agent 名'"
              style="width: 100%">
              <el-option v-for="a in editAgentOptions" :key="a" :label="a" :value="a" />
            </el-select>
            <div class="form-hint">根据所选用户的有效 token 自动列出；只有一个 Agent 时已自动填入。</div>
          </el-form-item>
        </template>
        <template v-if="editor.bind">
          <p>可保留现有资源，或勾选未绑定资源。最多 3 路电源。变更绑定需确认。</p>
          <div class="editor-filters">
            <el-radio-group v-model="editor.kind" size="small">
              <el-radio-button value="">全部</el-radio-button>
              <el-radio-button value="tcp-com">串口</el-radio-button>
              <el-radio-button value="powercom">电源</el-radio-button>
            </el-radio-group>
            <el-input v-model="editor.search" clearable placeholder="搜索节点、串口、插线板或通道" />
          </div>
          <div class="list editor-list">
            <p v-for="r in occupiedPower" :key="'bound-' + r.resource_id">
              {{ resourceLabel(r) }} · {{ bindingHint(r, cards) }}
            </p>
            <p v-if="!visibleEditorRows.length && !occupiedPower.length">没有匹配的资源，请检查筛选条件或通道占用情况。</p>
            <div v-for="r in visibleEditorRows" :key="r.resource_id" class="resource">
              <el-checkbox :model-value="editor.ids.includes(r.resource_id)" :disabled="busy || editorLocked(r)"
                @change="checked => toggleEdit(r, checked)">
                {{ resourceLabel(r) }}
              </el-checkbox>
              <small v-if="r.identity_changed">新接线，需核实</small>
              <template v-if="editor.ids.includes(r.resource_id)">
                <el-checkbox v-if="r.kind === 'powercom'" :disabled="busy" v-model="editor.board[r.resource_id]" title="禁止写入该通道">板号只读</el-checkbox>
                <el-input :disabled="busy" v-model="editor.changes.labels[r.resource_id]" placeholder="通道备注" maxlength="80"/>
              </template>
            </div>
          </div>
          <p>已选 {{ editor.ids.length - powerCount(editorRows()) }} 路串口 · {{ powerCount(editorRows()) }} / 3 路电源</p>
        </template>
        <template v-else>
          <el-form-item v-for="r in editor.pool" :key="r.resource_id" :label="resourceLabel(r)">
            <el-input v-model="editor.changes.labels[r.resource_id]" placeholder="通道备注" maxlength="80"/>
          </el-form-item>
        </template>
      </el-form>
      <template #footer><el-button @click="editor = null">取消</el-button>
        <el-button type="primary" :disabled="busy || !editor?.changes.name.trim() || (editor?.bind && !editor.ids.length)" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
:global(.debug-device-dialog .el-dialog__body) { display:flex; flex-direction:column; max-height:calc(88vh - 84px) }
:global(.debug-device-dialog .el-dialog__body > :not(.list)) { flex-shrink:0 }
.list { min-height: 0 }

.spread,.row,.resource { display:flex; align-items:center; gap:10px; flex-wrap:wrap }
.spread { justify-content:space-between; margin:12px 0 }
.cat-card .spread { margin:0; font-size:15px }
.tags { margin-top:10px }
.selector { margin: 12px 0 }
.selector strong { flex:1 }
h4 { margin:14px 0 6px; font-weight:600 }
.row .el-select,.resource .el-checkbox:first-child { flex:1; min-width:165px }
.el-button + .el-button,.el-checkbox { margin-right:0; margin-left:0 }
.resource { padding:5px 8px; border-bottom:1px solid var(--el-border-color-lighter) }
.resource .el-input { width:min(240px,100%) }
.list { max-height:52vh; overflow:auto; margin-top:10px; overflow-wrap:anywhere }
.share-form { margin-top: 8px }
.form-hint { color: #909399; font-size: 12px; line-height: 1.4; margin-top: 4px }
.editor-filters { display:flex; gap:10px; align-items:center; flex-wrap:wrap }
.editor-filters .el-input { flex:1 1 220px }
.editor-list { max-height:32vh }
.editor-list .resource .el-checkbox:first-child { flex-basis:300px; height:auto; min-height:32px; min-width:0 }
.editor-list :deep(.el-checkbox__label) { white-space:normal; overflow-wrap:anywhere }
.bound { margin-top:12px }
.bottom { border-top:1px solid var(--el-border-color); padding-top:12px }
.bottom .el-button + .el-button { margin-left:8px }
.devices { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(100%,440px),1fr)); gap:16px; align-items:start; grid-auto-rows:auto }
.did { user-select:all; color:var(--el-text-color-regular); font-size:13px }
.time { font-size:13px; margin:6px 0; color:var(--el-text-color-regular) }
article { display:flex; flex-direction:column; min-width:0; height:auto; background:var(--el-bg-color); overflow-wrap:anywhere; border:1px solid var(--el-border-color); border-radius:10px; padding:12px 16px 14px; margin:0 }
.card-head { display:flex; align-items:center; justify-content:space-between; gap:8px; min-width:0; margin-bottom:6px }
.card-head .card-name { flex:1 1 auto; min-width:0; max-width:160px; font-weight:600 }
.card-id-row, .card-lease-row { display:flex; align-items:center; gap:8px; min-height:24px; flex-wrap:nowrap }
.card-lease-label { color:var(--el-text-color-secondary); font-size:12px; flex:0 0 auto }
.card-body { flex:1 1 auto; min-width:0 }
.card-purpose { overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
.card-actions { margin-top:8px; padding-top:0; align-items:center }
.vdev-caps { display:flex; flex-direction:column; gap:6px }
.card-cap { min-width:0; padding:7px 9px; border:1px solid var(--el-border-color-lighter); border-radius:6px; background:var(--el-fill-color-blank) }
.card-cap--power { border-color:var(--el-color-warning-light-5) }
.card-cap-head { display:flex; align-items:center; gap:6px; min-width:0; flex-wrap:wrap }
.card-cap-name { flex:1 1 auto; min-width:0; font-size:12px; font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
.card-cap-state { flex:0 0 auto }
.card-cap-meta { margin-top:4px; font-size:12px; color:var(--el-text-color-secondary); overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
.card-cap-actions { display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin-top:6px }
.card-cap-hint { color:var(--el-text-color-secondary); font-size:12px }
.vdev-detail h4 { margin:14px 0 6px; font-weight:600; font-size:14px }
.vdev-detail-head { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:8px }
.vdev-detail-head :deep(.entity-name) { font-weight:700; font-size:15px; max-width:100% !important }
.vdev-detail-id { display:inline-flex; align-items:center; gap:6px; margin-left:auto }
.vdev-desc { margin-bottom:4px }
.vdev-caps { display:flex; flex-direction:column; gap:6px }
.vdev-cap { display:flex; align-items:center; gap:8px; flex-wrap:wrap; padding:6px 8px; border:1px solid var(--el-border-color-lighter); border-radius:6px }
.vdev-cap-name { font-size:13px }
.vdev-cap-meta { color:var(--el-text-color-secondary); font-size:12px }
.vdev-empty { color:var(--el-text-color-secondary); font-size:13px }
.vdev-instructions { white-space:pre-wrap; font-size:13px; color:var(--el-text-color-regular); margin:0 }
.focus { border-color:var(--el-color-primary) }
.conflict { background:var(--el-color-danger-light-9) }
h4,small,p,summary { color:var(--el-text-color-secondary) }
summary { cursor:pointer }
small { margin-left:6px }
</style>
