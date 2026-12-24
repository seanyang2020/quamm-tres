<script setup>
import { ref, watch } from 'vue'
import EntityId from './EntityId.vue'
import EntityName from './EntityName.vue'

const props = defineProps({
  device: { type: Object, required: true },
  api: { type: Function, required: true },
  formatLocal: { type: Function, required: true },
  admin: Boolean,
})
const history = ref(null)
const selected = ref(null)
const page = ref(1)
const loading = ref(false)
const error = ref(false)
const states = {
  GRANTED: '租用中', EXPIRING: '宽限期', RELEASED: '已释放', EXPIRED: '已过期', FORCED: '已回收',
}
const origins = { web: '网页申请', web_admin: '管理端短租', agent: 'Agent' }
const reasons = {
  released: '主动释放', expired: '到期回收', forced: '强制回收',
  heartbeat_lost: '心跳超时', credential_revoked: '凭据已撤销',
}

function duration(seconds) {
  if (seconds < 60) return seconds + ' 秒'
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor(seconds % 3600 / 60)
  return [hours && hours + ' 小时', minutes && minutes + ' 分钟'].filter(Boolean).join(' ')
}

let requestId = 0
async function load(number) {
  const id = ++requestId
  page.value = number
  loading.value = true
  error.value = false
  try {
    const path = '/api/devices/' + encodeURIComponent(props.device.device_id) + '/lease-history?page=' + number
    const result = await props.api(path)
    if (id !== requestId) return
    if (number > 1 && !result.items.length) return load(1)
    history.value = result
  } catch {
    if (id === requestId) error.value = true
  } finally {
    if (id === requestId) loading.value = false
  }
}

// 设备详情刷新、申请、续租和释放都会替换 device 对象。
watch(() => props.device, () => {
  selected.value = null
  load(1)
}, { immediate: true })
</script>

<template>
  <el-card shadow="never" class="dev-section lease-history">
    <template #header>
      <div class="heading">
        <span>租赁记录</span>
        <span class="muted">{{ admin ? '' : '仅本人 · ' }}近 72 小时<span v-if="history && !error"> · {{ history.total }} 次</span></span>
      </div>
    </template>
    <div v-if="error" class="message">
      租赁记录加载失败 <el-button link type="primary" @click="load(page)">重试</el-button>
    </div>
    <div v-else-if="!history" class="message">正在加载租赁记录…</div>
    <div v-else-if="!history.total" class="message">近 72 小时暂无租赁记录</div>
    <div v-else v-loading="loading">
      <button v-for="row in history.items" :key="row.lease_id" type="button" class="entry"
        @click="selected = row">
        <span class="summary">
          <span class="heading">
            <strong>{{ row.name || row.email }}</strong>
            <el-tag size="small" :type="row.state === 'GRANTED' ? 'success' : row.state === 'RELEASED' ? 'info' : 'warning'">
              {{ states[row.state] || row.state }}
            </el-tag>
          </span>
          <span class="heading muted">
            <span>{{ formatLocal(row.granted_at) }}</span>
            <span>{{ row.released_at ? '共' : '已用' }} {{ duration(row.duration_seconds) }}</span>
          </span>
        </span>
        <span class="arrow" aria-hidden="true">›</span>
      </button>
      <el-pagination v-if="history.total > history.page_size" small layout="prev, pager, next"
        :pager-count="5" :total="history.total" :page-size="history.page_size" :current-page="page"
        :disabled="loading" @current-change="load" />
    </div>
  </el-card>
  <el-dialog :model-value="!!selected" title="租赁详情" width="min(480px, 94vw)"
    append-to-body @close="selected = null">
    <el-descriptions v-if="selected" :column="1" border size="small" class="details">
      <el-descriptions-item label="设备"><EntityName :name="device.display_name" :device-id="device.device_id" /></el-descriptions-item>
      <el-descriptions-item label="租用人">{{ selected.name }} {{ selected.email }}</el-descriptions-item>
      <el-descriptions-item label="状态">{{ states[selected.state] || selected.state }}</el-descriptions-item>
      <el-descriptions-item label="用途">{{ selected.purpose || '—' }}</el-descriptions-item>
      <el-descriptions-item label="来源">{{ origins[selected.origin] || selected.origin }} {{ selected.agent_label }}</el-descriptions-item>
      <el-descriptions-item label="开始时间">{{ formatLocal(selected.granted_at) }}</el-descriptions-item>
      <el-descriptions-item label="到期时间">{{ formatLocal(selected.expires_at) }}</el-descriptions-item>
      <el-descriptions-item label="结束时间">{{ selected.released_at ? formatLocal(selected.released_at) : '尚未结束' }}</el-descriptions-item>
      <el-descriptions-item label="占用时长">{{ duration(selected.duration_seconds) }}</el-descriptions-item>
      <el-descriptions-item v-if="selected.end_reason" label="结束原因">{{ reasons[selected.end_reason] || selected.end_reason }}</el-descriptions-item>
      <el-descriptions-item label="租约 ID"><EntityId :id="selected.lease_id" kind="lease" /></el-descriptions-item>
    </el-descriptions>
  </el-dialog>
</template>

<style scoped>
.heading, .entry { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.muted, .message { font-size: 12px; color: var(--el-text-color-secondary); font-weight: 400; flex-wrap: wrap; }
.message { text-align: center; padding: 14px 0; }
.entry { width: 100%; text-align: left; padding: 10px 4px; border: 0; background: transparent;
  color: var(--el-text-color-primary); cursor: pointer; font: inherit; font-size: 13px; }
.entry + .entry { border-top: 1px solid var(--el-border-color-lighter); }
.entry:hover, .entry:focus-visible { background: var(--el-fill-color-light); color: var(--el-color-primary); }
.summary { flex: 1; min-width: 0; }
.summary strong { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.summary .muted { margin-top: 5px; }
.arrow { color: var(--el-text-color-secondary); font-size: 18px; }
.el-pagination { justify-content: center; margin-top: 8px; }
.details :deep(.el-descriptions__label) { width: 86px; }
.details :deep(.el-descriptions__content) { overflow-wrap: anywhere; }
</style>
