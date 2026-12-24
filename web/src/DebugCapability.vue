<script setup>
import { computed } from 'vue'
import { resourceLabel } from './debug-resources.mjs'

const props = defineProps({
  channel: { type: Object, required: true },
  card: { type: Object, required: true },
  state: { type: Object, default: null },
  busy: Boolean,
  canQuery: Boolean,
  operable: Boolean,
  hint: String,
})
defineEmits(['power', 'query', 'open'])

const isPower = computed(() => props.channel.kind === 'powercom')
const label = computed(() => resourceLabel(props.channel))
const meta = computed(() => {
  const r = props.channel
  const parts = []
  if (r.baud) parts.push(String(r.baud) + ' baud')
  if (r.access === 'read_only' || r.role === 'board_id') parts.push('只读 / 板号')
  if (r.endpoint) parts.push(r.endpoint)
  const note = r.note || (r.label && r.label !== r.key ? r.label : '')
  if (note) parts.push(note)
  const proto = r.capabilities?.modem?.protocols?.join(' / ')
  if (proto) parts.push(proto)
  return parts.join(' · ')
})
const loading = computed(() => !!(props.state && props.state.loading))
const stateText = computed(() => {
  if (!props.canQuery) return '未占用'
  if (loading.value) return '查询中'
  if (!props.state) return '—'
  if (props.state.error) return '查询失败'
  const s = String(props.state.state || '').toLowerCase()
  return s === 'on' ? '开' : s === 'off' ? '关' : (s || '未知')
})
const stateType = computed(() => {
  if (!props.canQuery || props.state?.error) return 'info'
  const s = String(props.state?.state || '').toLowerCase()
  return s === 'on' ? 'success' : s === 'off' ? 'info' : 'warning'
})
const canOpen = computed(() => !!props.channel.node_id && (props.channel.slot != null || !!props.channel.endpoint))
</script>

<template>
  <div class="card-cap" :class="{ 'card-cap--power': isPower, 'card-cap--idle': isPower && !operable }">
    <div class="card-cap-head">
      <el-tag size="small" :type="isPower ? 'warning' : 'info'" effect="plain">{{ isPower ? '电源' : '串口' }}</el-tag>
      <span class="card-cap-name" :title="label">{{ label }}</span>
      <template v-if="isPower">
        <el-tooltip :content="state?.error || ('PowerCom 通道状态：' + stateText)" placement="top">
          <el-tag size="small" :type="stateType" effect="plain" class="card-cap-state">{{ stateText }}</el-tag>
        </el-tooltip>
        <el-button v-if="canQuery" link size="small" :loading="loading" :disabled="loading || busy"
          @click="$emit('query')">刷新</el-button>
      </template>
    </div>
    <div v-if="meta" class="card-cap-meta" :title="meta">{{ meta }}</div>
    <div v-if="isPower" class="card-cap-actions">
      <el-button size="small" type="success" :loading="busy" :disabled="!operable || busy || loading"
        @click="$emit('power', 'power_on')">开</el-button>
      <el-button size="small" type="warning" :loading="busy" :disabled="!operable || busy || loading"
        @click="$emit('power', 'power_off')">关</el-button>
      <el-button size="small" :loading="busy" :disabled="!operable || busy || loading"
        @click="$emit('power', 'power_cycle')">重启</el-button>
      <span v-if="!operable && hint" class="card-cap-hint">{{ hint }}</span>
    </div>
    <div v-else class="card-cap-actions">
      <el-button size="small" type="primary" :disabled="!canOpen" @click="$emit('open')">浏览器打开</el-button>
      <span v-if="!canOpen" class="card-cap-hint">缺少节点或串口信息</span>
    </div>
  </div>
</template>