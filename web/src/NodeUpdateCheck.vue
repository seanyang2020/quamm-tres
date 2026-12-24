<script setup>
import { onUnmounted, ref, watch } from 'vue'
const props = defineProps({ nodeId: String, request: Function })
const status = ref(null), busy = ref(false), error = ref('')
const states = {
  idle: '尚未请求', queued: '等待下一次心跳', delivered: '已下发，等待回执',
  received: '端侧已收到', checking: '检查中', current: '已是最新版本',
  available: '发现更新，请查看本机策略', waiting_idle: '等待空闲或维护窗口',
  scheduled: '已安排安装，等待新版上线', disabled: '本机禁止远程检查',
  incompatible: '版本不兼容', manual_required: '需要手动升级',
  busy: '已有检查或请求过于频繁', retry_later: '暂未完成，稍后重试', expired: '请求已过期',
}
const policies = {
  unsupported: '等待支持远程检查的客户端上报（1.2.69 起）',
  offline: '最近未收到节点心跳', disabled: '本机已关闭远程检查', manual: '本机策略为仅手动'
}
let timer, generation = 0
async function refresh(trigger = false) {
  const id = ++generation
  clearTimeout(timer)
  busy.value = true
  error.value = ''
  try {
    const res = await props.request('/api/update/nodes/' + encodeURIComponent(props.nodeId) + '/check',
      trigger ? {method: 'POST', headers: {'X-TRES-Action':'check-update'}} : {})
    if (id !== generation) return
    status.value = res
    if (['queued','delivered','received','checking'].includes(res.state)) timer = setTimeout(refresh, 10000)
  } catch {
    if (id === generation) error.value = '无法获取检查状态，请刷新'
  } finally {
    if (id === generation) busy.value = false
  }
}
watch(() => props.nodeId, () => { status.value = null; refresh() }, {immediate:true})
onUnmounted(() => { generation++; clearTimeout(timer) })
</script>
<template>
  <div class="node-update">
    <strong>端侧更新</strong>
    <span>{{ status?.version || '' }}</span>
    <el-button size="small" type="primary" plain :disabled="busy || status?.policy !== 'enabled'"
      @click="refresh(true)">立即检查更新</el-button>
    <el-button size="small" link :disabled="busy" @click="refresh()">刷新状态</el-button>
    <span role="status">{{ error || policies[status?.policy] || states[status?.state] || '读取中' }}</span>
    <small>下一次心跳检查，安装遵循本机策略和空闲保护</small>
  </div>
</template>
<style scoped>
.node-update{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin:10px 0 14px;font-size:13px}
.node-update small{color:#60758c}
</style>
