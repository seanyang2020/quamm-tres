<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  MISSING_TEXT, MODE_TEXT, OLD_CLIENT_TEXT, QUEUE_TTL_SECONDS, STATE_TEXT,
  TRACE_TTL_SECONDS, capabilityStatus, compareReceipts, createSessionPayload,
  displayValue, filterEvents, isExpired, isTerminal, listPortNames,
  remainingSeconds, resolveClient, sanitizeSnapshot,
} from './diagClient.mjs'

const props = defineProps({
  nodeId: { type: String, required: true },
  ports: { type: Array, default: () => [] },
  capabilities: { type: [Object, Array, String], default: null },
  client: { type: [Object, Function], default: null },
  request: { type: Function, default: null },
  api: { type: Function, default: null },
  now: { type: Function, default: () => Date.now() },
})

const emit = defineEmits(['started', 'stopped', 'expired', 'error'])

const selected = ref([])
const mode = ref('snapshot')
const reason = ref('')
const ticketRef = ref('')
const ttl = ref(QUEUE_TTL_SECONDS)
const busy = ref(false)
const error = ref('')
const session = ref(null)
const events = ref([])
const ackSeq = ref(0)
const gap = ref(false)
const filterCom = ref('')
const filterStage = ref('')
const filterText = ref('')
const nowMs = ref(props.now())

let pollTimer = 0
let clockTimer = 0
let streamHandle = null
let generation = 0

const diag = computed(() => resolveClient(props.client || props.request || props.api))
const status = computed(() => capabilityStatus(props.capabilities))
const availablePorts = computed(() => listPortNames(props.ports))
const centerPorts = computed(() => sanitizeSnapshot({ ports: props.ports }).ports)
const endpointPorts = computed(() => session.value?.snapshot?.ports || [])
const comparison = computed(() => compareReceipts(
  endpointPorts.value,
  session.value?.center?.ports?.length ? session.value.center.ports : centerPorts.value,
))
const visibleEvents = computed(() => filterEvents(events.value, {
  com: filterCom.value, stage: filterStage.value, text: filterText.value,
}))
const remaining = computed(() => remainingSeconds(session.value?.expires_at, nowMs.value))
const expired = computed(() => isExpired(session.value, nowMs.value))
const running = computed(() => session.value && !isTerminal(session.value.state) && !expired.value)
const stateLabel = computed(() => STATE_TEXT[session.value?.state] || session.value?.state || '未开始')

function resetForm() {
  selected.value = availablePorts.value.slice(0, 1)
  mode.value = 'snapshot'
  ttl.value = QUEUE_TTL_SECONDS
  reason.value = ''
  ticketRef.value = ''
}

function stopTimers() {
  clearTimeout(pollTimer)
  clearInterval(clockTimer)
  pollTimer = 0
  clockTimer = 0
  streamHandle?.close?.()
  streamHandle = null
}

function tick() {
  nowMs.value = props.now()
  if (session.value && expired.value && !isTerminal(session.value.state)) {
    session.value = { ...session.value, state: 'expired' }
    stopTimers()
    emit('expired', session.value)
  }
}

async function refresh() {
  const client = diag.value
  const current = session.value
  if (!client || !current?.session_id) return
  const id = ++generation
  try {
    const next = await client.getSession(current.session_id)
    if (id !== generation) return
    session.value = next
    if (next.events?.events?.length && !events.value.length) {
      events.value = next.events.events
      ackSeq.value = next.events.ack_seq
      gap.value = next.events.gap
    }
    if (next.mode === 'trace' || mode.value === 'trace') {
      const batch = await client.getEvents(current.session_id, ackSeq.value)
      if (id !== generation) return
      if (batch.gap) gap.value = true
      if (batch.events.length) {
        const seen = new Set(events.value.map((e) => e.seq))
        events.value = events.value.concat(batch.events.filter((e) => !seen.has(e.seq)))
      }
      if (batch.events.length) ackSeq.value = batch.events[batch.events.length - 1].seq
    }
    tick()
    if (isTerminal(session.value.state) || expired.value) stopTimers()
  } catch (e) {
    if (id === generation) {
      error.value = e.message || '诊断状态读取失败'
      emit('error', e)
    }
  }
}

function startWatch() {
  stopTimers()
  clockTimer = setInterval(tick, 1000)
  const loop = async () => {
    await refresh()
    if (running.value) pollTimer = setTimeout(loop, 2000)
  }
  loop()
  const client = diag.value
  if (client?.subscribe && session.value?.session_id) {
    streamHandle = client.subscribe(session.value.session_id, {
      onBatch(batch) {
        if (batch.gap) gap.value = true
        const seen = new Set(events.value.map((e) => e.seq))
        events.value = events.value.concat(batch.events.filter((e) => !seen.has(e.seq)))
        ackSeq.value = Math.max(ackSeq.value, batch.ack_seq)
      },
      onError(e) { error.value = e?.message || '事件流中断，已改用轮询' },
    })
  }
}

async function start(nextMode) {
  error.value = ''
  if (status.value !== 'ready') {
    error.value = status.value === 'upgrade' ? OLD_CLIENT_TEXT : '未知授权，已拒绝启动诊断'
    return
  }
  if (!reason.value.trim() || !/^[a-zA-Z0-9_.:-]{1,80}$/.test(ticketRef.value.trim())) {
    error.value = '请填写排查原因和工单编号（不要粘贴含密钥的链接）'
    return
  }
  const client = diag.value
  if (!client) {
    error.value = '未注入请求客户端'
    return
  }
  busy.value = true
  try {
    mode.value = nextMode
    if (nextMode === 'trace' && (!ttl.value || ttl.value <= QUEUE_TTL_SECONDS)) ttl.value = TRACE_TTL_SECONDS
    if (nextMode === 'snapshot') ttl.value = Math.min(ttl.value || QUEUE_TTL_SECONDS, QUEUE_TTL_SECONDS)
    const payload = createSessionPayload({
      nodeId: props.nodeId,
      ports: selected.value,
      mode: nextMode,
      reason: reason.value,
      ticketRef: ticketRef.value,
      ttl: ttl.value,
    })
    ttl.value = payload.ttl
    events.value = []
    ackSeq.value = 0
    gap.value = false
    session.value = await client.startSession(payload)
    emit('started', session.value)
    startWatch()
  } catch (e) {
    error.value = e.message || '启动诊断失败'
    emit('error', e)
  } finally {
    busy.value = false
  }
}

async function stop() {
  const client = diag.value
  if (!client || !session.value?.session_id) return
  busy.value = true
  error.value = ''
  try {
    generation++
    session.value = await client.stopSession(session.value.session_id)
    stopTimers()
    emit('stopped', session.value)
  } catch (e) {
    error.value = e.message || '停止诊断失败'
    emit('error', e)
  } finally {
    busy.value = false
  }
}

function downloadEvents() {
  if (!session.value) return
  const data = JSON.stringify({
    session_id: session.value.session_id, collected_at: session.value.collected_at,
    snapshot: session.value.snapshot, center: session.value.center,
    gap: gap.value, events: visibleEvents.value,
  }, null, 2)
  const link = document.createElement('a')
  link.href = URL.createObjectURL(new Blob([data], { type: 'application/json' }))
  link.download = 'diagnostics-' + session.value.session_id + '.json'
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}

function togglePort(com, checked) {
  if (checked) {
    if (!selected.value.includes(com)) selected.value = selected.value.concat(com)
  } else {
    selected.value = selected.value.filter((item) => item !== com)
  }
}

watch(() => props.nodeId, () => {
  resetForm()
}, { immediate: true, deep: true })

onMounted(() => { nowMs.value = props.now() })
onUnmounted(() => {
  generation++
  stopTimers()
  if (running.value && session.value?.session_id) diag.value?.stopSession(session.value.session_id).catch(() => {})
})
</script>

<template>
  <section class="node-diag">
    <header class="spread">
      <div>
        <h3>远程诊断</h3>
        <p class="muted">{{ nodeId }} · 只读快照与状态事件，不打开串口、不改租约</p>
      </div>
      <div class="muted" v-if="session">
        {{ MODE_TEXT[session.mode] || session.mode }} · {{ stateLabel }}
        <span v-if="remaining != null"> · 剩余 {{ remaining }} 秒</span>
      </div>
    </header>

    <p v-if="status === 'upgrade'" class="banner warn">需升级：当前节点客户端未声明 diag_v1，请升级后再读取远程状态。</p>
    <p v-else-if="status === 'unknown'" class="banner warn">未知授权，已拒绝启动诊断。</p>
    <p v-else-if="error" class="banner bad">{{ error }}</p>
    <p v-if="gap" class="banner warn">事件序号存在缺口，页面仅展示已收到的记录。</p>
    <p v-if="expired" class="banner warn">会话已到期，端侧应自行退出。</p>

    <form class="panel" @submit.prevent="start('snapshot')">
      <div class="ports">
        <label v-for="com in availablePorts" :key="com">
          <input type="checkbox" :checked="selected.includes(com)" :disabled="busy || running || status !== 'ready'"
            @change="togglePort(com, $event.target.checked)">
          {{ com }}
        </label>
        <span v-if="!availablePorts.length" class="muted">未采到可选端口</span>
      </div>
      <div class="fields">
        <label>原因 <input v-model="reason" maxlength="200" :disabled="busy || running || status !== 'ready'" placeholder="排查原因"></label>
        <label>工单 <input v-model="ticketRef" maxlength="80" :disabled="busy || running || status !== 'ready'" placeholder="ticket_ref"></label>
        <label>时限
          <input v-model.number="ttl" type="number" min="1" :max="mode === 'trace' ? 1800 : 120"
            :disabled="busy || running || status !== 'ready'">
        </label>
      </div>
      <div class="actions">
        <button type="submit" :disabled="busy || running || status !== 'ready' || !selected.length">读取状态</button>
        <button type="button" :disabled="busy || running || status !== 'ready' || !selected.length" @click="start('trace')">跟踪 10 分钟</button>
        <button type="button" :disabled="busy || !session || isTerminal(session.state)" @click="stop">停止</button>
      </div>
    </form>

    <div v-if="session" class="panel">
      <p class="muted">
        会话 {{ session.session_id || '未采到' }}
        · 采集 {{ session.collected_at || MISSING_TEXT }}
        · 中心 {{ session.center_collected_at || MISSING_TEXT }}
        · boot {{ session.boot_id || MISSING_TEXT }}
        · 接线代次 {{ session.wiring_generation ?? MISSING_TEXT }}
      </p>
      <button type="button" :disabled="!session.collected_at" @click="downloadEvents">导出快照与已筛选事件</button>
      <p v-if="session.reject_reason" class="banner bad">拒绝原因：{{ session.reject_reason }}</p>
      <table>
        <thead>
          <tr>
            <th>端口</th>
            <th>端侧勾选 / 在线 / TCP / 身份 / 跳过 / 绑定</th>
            <th>中心回执</th>
            <th>差异</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in comparison" :key="row.com" :class="{ mismatch: !row.match }">
            <td>{{ row.com }}</td>
            <td>
              {{ displayValue(row.endpoint.selected) }} /
              {{ displayValue(row.endpoint.online) }} /
              {{ displayValue(row.endpoint.tcp) }} /
              {{ displayValue(row.endpoint.identity_state) }} /
              {{ displayValue(row.endpoint.skip_reason) }} /
              {{ displayValue(row.endpoint.binding) }}
            </td>
            <td>
              {{ displayValue(row.center.selected) }} /
              {{ displayValue(row.center.online) }} /
              {{ displayValue(row.center.tcp) }} /
              {{ displayValue(row.center.identity_state) }} /
              {{ displayValue(row.center.skip_reason) }} /
              {{ displayValue(row.center.binding) }}
            </td>
            <td>{{ row.match ? '一致' : row.diffs.join('、') }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="session && (session.mode === 'trace' || events.length)" class="panel">
      <div class="fields">
        <label>端口
          <select v-model="filterCom">
            <option value="">全部</option>
            <option v-for="com in availablePorts" :key="com" :value="com">{{ com }}</option>
          </select>
        </label>
        <label>阶段 <input v-model="filterStage" placeholder="stage"></label>
        <label>筛选 <input v-model="filterText" placeholder="结果 / 原因码"></label>
      </div>
      <p v-if="!visibleEvents.length" class="muted">暂无匹配事件</p>
      <ol v-else class="events">
        <li v-for="ev in visibleEvents" :key="ev.seq">
          <code>#{{ ev.seq }}</code>
          {{ ev.ts_utc || MISSING_TEXT }}
          {{ ev.com || MISSING_TEXT }}
          {{ ev.stage || MISSING_TEXT }}
          {{ ev.result || MISSING_TEXT }}
          {{ ev.reason_code || MISSING_TEXT }}
        </li>
      </ol>
    </div>
  </section>
</template>

<style scoped>
.node-diag { display: flex; flex-direction: column; gap: 12px; color: var(--el-text-color-primary, #1f2a37); }
.spread, .fields, .actions, .ports { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.spread { justify-content: space-between; }
h3 { margin: 0; font-size: 16px; }
.muted { margin: 4px 0 0; font-size: 12px; color: var(--el-text-color-secondary, #667085); }
.panel { border: 1px solid var(--el-border-color, #d0d5dd); border-radius: 10px; padding: 12px; }
.fields label, .ports label { display: flex; align-items: center; gap: 6px; font-size: 13px; }
input, select, button { font: inherit; }
input, select { padding: 4px 8px; border: 1px solid var(--el-border-color, #d0d5dd); border-radius: 6px; }
button { padding: 6px 12px; border-radius: 6px; border: 1px solid var(--el-border-color, #d0d5dd); background: #fff; cursor: pointer; }
button[type="submit"] { background: var(--el-color-primary, #2563eb); color: #fff; border-color: transparent; }
button:disabled { opacity: .55; cursor: not-allowed; }
.banner { margin: 0; padding: 8px 10px; border-radius: 8px; font-size: 13px; }
.warn { background: #fff7e6; color: #ad6800; }
.bad { background: #fff1f0; color: #a8071a; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { border-bottom: 1px solid var(--el-border-color-lighter, #eee); text-align: left; padding: 6px 4px; vertical-align: top; }
.mismatch { background: #fff7e6; }
.events { margin: 8px 0 0; padding-left: 18px; font-size: 13px; }
.events li { margin: 4px 0; }
code { margin-right: 6px; }
</style>
