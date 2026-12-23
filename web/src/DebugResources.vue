<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { claimInstruction, creationPayload, idleTcpTarget, nodeOptions, sections } from './debug-resources.mjs'

const props = defineProps({ admin: Boolean, api: { type: Function, required: true } })
const open = ref(false), creating = ref(false), busy = ref(false)
const cards = ref([]), resources = ref([]), nodes = ref([]), ids = ref([])
const advanced = ref(false)
const search = ref(''), notes = ref({}), board = ref({}), error = ref(''), conflict = ref(null)
const focus = ref(''), instruction = ref(null), manual = ref(false), now = ref(Date.now())
const options = computed(() => nodeOptions(resources.value))
const groups = computed(() => sections(resources.value, nodes.value, search.value))
const picked = computed(() => resources.value.filter(r => ids.value.includes(r.resource_id)))
const powers = computed(() => picked.value.filter(r => r.kind === 'powercom').length)
const waiting = computed(() => cards.value.filter(c => c.state === 'RESERVED').length)
const state = { RESERVED: '等待接入', GRANTED: '使用中', RELEASING: '释放中' }
const channels = c => [...c.serial_channels, ...c.power_channels]
const left = c => Math.max(0, Math.ceil((c.until - now.value) / 60000))
const locked = r => !ids.value.includes(r.resource_id) && (picked.value.length >= 19 || (r.kind === 'powercom' && powers.value >= 3))
const failed = r => conflict.value?.node_id === r.node_id && conflict.value.key === r.key
let heartbeatSeconds = 0
let timer, refreshing = false, version = 0, lastBeat = 0, lastRefresh = 0
const post = (op, data) => props.api('/api/debug/' + op, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
})

function reset() {
  advanced.value = false
  ids.value = []
  nodes.value = options.value.length === 1 ? [options.value[0].id] : []
  notes.value = {}
  board.value = {}
  search.value = ''
  conflict.value = null
  error.value = ''
}

function toggle(r, checked) {
  if (busy.value || locked(r)) return
  if (checked) ids.value.push(r.resource_id)
  else ids.value = ids.value.filter(id => id !== r.resource_id)
}
function selectNodes(next) {
  const removed = picked.value.filter(r => !next.includes(r.node_id))
  if (removed.length && !window.confirm('将取消选择 ' + removed.map(r => r.key).join('、') + '，继续吗？')) return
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
    const available = new Set(data.resources.map(r => r.resource_id))
    const lost = picked.value.filter(r => !available.has(r.resource_id))
    resources.value = data.resources
    if (lost.length) {
      error.value = '资源已变化，请重新选择 ' + lost.map(r => r.key).join('、')
      ids.value = ids.value.filter(id => available.has(id))
    }
    nodes.value = nodes.value.filter(id => options.value.some(o => o.id === id))
    if (!nodes.value.length && options.value.length === 1) nodes.value = [options.value[0].id]
    cards.value = (data.cards || []).map(c => ({ ...c, until: Date.now() + c.remaining_seconds * 1000 }))
    if (instruction.value && !cards.value.some(matchesInstruction)) instruction.value = null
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
}
function back() {
  creating.value = false
  reset()
}
watch(open, value => {
  if (value) refresh()
  else { back(); instruction.value = null; focus.value = '' }
})

async function operate(op, data, msg) {
  if (busy.value) return
  busy.value = true
  version++
  refreshing = false
  error.value = ''
  conflict.value = null
  try {
    const result = await post(op, data)
    if (op === 'apply') {
      focus.value = result.lease.lease_id
      back()
    }
    ElMessage.success(result.state === 'RELEASING' ? '正在等待节点确认释放' : msg)
    await refresh()
  } catch (e) {
    error.value = e.message
    conflict.value = e.detail
    if (op === 'apply') {
      await refresh()
      const match = cards.value.find(c => c.request_id === data.request_id)
      if (match && match.state === 'GRANTED') {
        focus.value = match.lease_id
        back()
        ElMessage.success('已核对创建结果')
      }
    }
  } finally { busy.value = false }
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
  const payload = creationPayload(picked.value, notes.value, board.value, id)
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
          c.lease_id + '", code="' + data.code + '")，按返回间隔 res_heartbeat，需要时 res_renew，结束后 res_release。' }
    }
    try {
      await navigator.clipboard.writeText(instruction.value.text)
      ElMessage.success('已复制给 Agent，请在到期前接入')
    } catch {
      manual.value = true
      ElMessage.warning('浏览器未允许复制，请手动复制下方接入指令')
    }
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}
async function manage(op, c) {
  const data = { lease_id: c.lease_id }
  try {
    if (op === 'release') await ElMessageBox.confirm('将释放整组串口和电源，确定继续？', c.name)
    if (op === 'rename' || op === 'revoke') {
      const rename = op === 'rename'
      const { value } = await ElMessageBox.prompt(rename ? '设备名称' : '将中断所有通道，请填写回收原因', c.name, {
        inputValue: rename ? c.name : '', inputValidator: v => !!v?.trim() && v.length <= 80 || '请输入 1 至 80 个字符',
      })
      if (rename) data.name = value
      else Object.assign(data, { device_id: c.device_id, reason: value, confirm: true })
    }
    await operate(op, data, { release: '已释放', revoke: '已回收', rename: '已改名', renew: '已续期' }[op])
  } catch { /* cancelled */ }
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
onUnmounted(() => { clearInterval(timer); version++ })
</script>

<template>
  <el-card shadow="hover" class="cat-card" tabindex="0" role="button" @click="open = true" @keydown.enter="open = true">
    <div class="spread"><strong>虚拟设备</strong><el-tag size="small" type="info">共 {{ cards.length }}</el-tag></div>
    <div class="row tags">
      <el-tag size="small" type="success">使用中 {{ cards.filter(c => c.state === 'GRANTED').length }}</el-tag>
      <el-tag size="small" type="warning">等待接入 {{ waiting }}</el-tag>
    </div>
  </el-card>
  <el-dialog v-model="open" :title="creating ? '创建虚拟设备' : '虚拟设备'" width="min(800px, 95vw)" top="6vh" class="debug-device-dialog" append-to-body
    :close-on-click-modal="false" :close-on-press-escape="!busy" :show-close="!busy">
    <el-button v-if="creating && error && idleTarget" :disabled="busy" type="warning" @click="confirmDisconnect">
      断开 {{ idleTarget.key }} 空闲 TCP 连接并重试
    </el-button>
    <el-alert v-if="error" type="error" :title="error" @close="error = ''" show-icon />
    <template v-if="creating">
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
      </div>
      <div class="spread bottom">
        <span>已选 {{ picked.length - powers }} 路串口 · {{ powers }} / 3 路电源{{ picked.length >= 19 ? '（已达上限）' : '' }}</span>
        <div><el-button :disabled="busy" @click="back">取消</el-button>
        <el-button type="primary" :disabled="!picked.length" :loading="busy" @click="create">创建</el-button></div>
      </div>
    </template>
    <template v-else>
      <div class="spread">
        <span>创建后立即占用，默认 30 分钟</span>
        <el-button type="primary" @click="start" :disabled="busy">创建虚拟设备</el-button>
      </div>
      <div class="list">
        <el-empty v-if="!cards.length" description="暂无虚拟设备" :image-size="70" />
        <article v-for="c in cards" :key="c.device_id" :class="{ focus: c.lease_id && c.lease_id === focus }">
          <div class="spread"><strong>{{ c.name }} <small>#{{ c.device_id.slice(-6) }}</small></strong>
            <el-tag :type="c.state === 'GRANTED' ? 'success' : 'warning'">{{ state[c.state] }} · {{ left(c) }} 分钟</el-tag>
          </div>
          <p v-if="c.masked">DeskSerialHub · 等待指定 Agent 接入</p>
          <p v-else>{{ c.source === 'node' ? 'DeskSerialHub' : 'TRES' }} · {{ c.serial_channels.length }} 路串口 · {{ c.power_channels.length }} 路电源</p>
          <details v-if="!c.masked"><summary>资源详情</summary>
            <p v-for="r in channels(c)" :key="r.resource_id">{{ r.node_name || r.node_id }} · {{ r.key }} {{ r.baud }}
              {{ r.note || (r.label !== r.key ? r.label : '') }} {{ r.access === 'read_only' ? '只读' : '' }}
              {{ r.capabilities?.modem?.protocols?.join(' / ') }}</p>
          </details>
          <div v-if="!c.masked" class="row tags">
            <el-button v-if="c.can_copy_invitation" type="primary" :disabled="busy || !left(c)" @click="copy(c)">复制给 Agent</el-button>
            <template v-if="c.owned && c.state === 'GRANTED'">
              <el-button v-if="c.origin === 'web'" type="primary" :disabled="busy" @click="copy(c)">复制给 Agent</el-button>
              <el-button :disabled="busy" @click="manage('renew',c)">续期</el-button>
              <el-button :disabled="busy" @click="manage('release',c)">释放</el-button>
            </template>
            <el-dropdown v-if="c.state !== 'RELEASING' && (admin || c.owned)" @command="op => manage(op,c)">
              <el-button text :disabled="busy">更多</el-button>
              <template #dropdown><el-dropdown-menu>
                <el-dropdown-item v-if="c.owned" command="rename">改名</el-dropdown-item>
                <el-dropdown-item v-if="admin" command="revoke">紧急回收</el-dropdown-item>
              </el-dropdown-menu></template>
            </el-dropdown>
          </div>
          <el-input v-if="manual && matchesInstruction(c)" type="textarea" readonly :rows="4"
            :model-value="instruction.text" @focus="e => e.target.select()" />
        </article>
      </div>
    </template>
  </el-dialog>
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
.bottom { border-top:1px solid var(--el-border-color); padding-top:12px }
.bottom .el-button + .el-button { margin-left:8px }
article { border:1px solid var(--el-border-color); border-radius:10px; padding:4px 16px 14px; margin:12px 0 }
.focus { border-color:var(--el-color-primary) }
.conflict { background:var(--el-color-danger-light-9) }
h4,small,p,summary { color:var(--el-text-color-secondary) }
summary { cursor:pointer }
small { margin-left:6px }
</style>
