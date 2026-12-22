<script setup>
import { ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

const props = defineProps({ admin: Boolean, api: { type: Function, required: true } })
const open = ref(false)
const busy = ref(false)
const catalog = ref({ devices: [], resources: [], leases: [] })
const selection = ref([])
const purpose = ref('串口联调')
const minutes = ref(30)
const instruction = ref('')
const filter = ref('')
const invite = ref('')
const secret = ref('')
const line = r => [r.node_name || r.node_id, r.key, r.label, r.role, r.access, r.endpoint].filter(Boolean).join(' · ')
const matches = text => text.toLowerCase().includes(filter.value.trim().toLowerCase())

async function request(op, payload = {}) {
  if (busy.value) return
  busy.value = true
  instruction.value = ''
  try {
    if (op) {
      const result = await props.api('/api/debug/' + op, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      if (op === 'handoff') {
        if (!open.value) return
        instruction.value = '请用同账号的 quamm-tres 在 5 分钟内执行 res_debug_accept(lease_id="' +
          payload.lease_id + '", code="' + result.code + '")，按返回间隔 res_heartbeat，需要时 res_renew，结束后 res_release。'
        try {
          await navigator.clipboard.writeText(instruction.value)
          ElMessage.success('已复制一次性交接说明')
        } catch { ElMessage.info('请手动复制下方交接说明') }
        return
      }
      if (op === 'claim' || op === 'revoke') {
        secret.value = ''
        invite.value = ''
      }
      ElMessage.success(({ claim: '认领成功', revoke: '已紧急回收', apply: '申请成功', renew: '已续期', release: '已释放' })[op])
    }
    selection.value = []
    catalog.value = await props.api('/api/debug/resources')
  } catch (error) {
    ElMessage.error(error.message)
  } finally {
    busy.value = false
  }
}
function claim() {
  request('claim', { device_id: invite.value.trim(), claim_code: secret.value.trim(), minutes: minutes.value })
}
async function revoke() {
  const device_id = invite.value.trim()
  try {
    const { value } = await ElMessageBox.prompt('将中断 ' + device_id + ' 的所有通道，请填写回收原因', '紧急回收', {
      type: 'warning', confirmButtonText: '确认回收', inputValidator: v => !!v?.trim() || '原因必填',
    })
    request('revoke', { device_id, confirm: true, reason: value })
  } catch { /* cancelled */ }
}
function apply() {
  request('apply', { resource_ids: selection.value, minutes: minutes.value, purpose: purpose.value })
}
async function release(lease) {
  try { await ElMessageBox.confirm('释放该租约内的全部串口和电源？', lease.lease_id) }
  catch { return }
  request('release', { lease_id: lease.lease_id })
}
</script>

<template>
  <el-button type="primary" plain @click="open = true">虚拟调试设备</el-button>
  <el-dialog v-model="open" title="虚拟调试设备" width="min(880px, 95vw)" append-to-body
    @open="request()" @close="instruction = ''; secret = ''">
    <section v-loading="busy" class="debug-res">
      <div class="controls">
        <el-input v-model="purpose" placeholder="用途" aria-label="用途" />
        <el-input-number v-model="minutes" :min="1" :precision="0" aria-label="申请或续期分钟数" /> 分钟
        <el-button @click="request()">刷新</el-button>
      </div>
      <h4>认领 DeskSerialHub 临时设备</h4>
      <div class="controls">
        <el-input v-model="invite" placeholder="DBG- 设备编号" />
        <el-input v-model="secret" type="password" autocomplete="off" placeholder="一次性认领码" />
        <el-button type="primary" :disabled="!invite.trim() || !secret.trim()" @click="claim">认领</el-button>
        <el-button v-if="admin" type="danger" plain :disabled="!invite.trim()" @click="revoke">紧急回收</el-button>
      </div>
      <p>私有设备仅凭码认领。受保护的通道通过 Agent 的租约工具访问，TCP 直连已禁用。</p>
      <details v-if="admin && catalog.managed?.length">
        <summary>管理本中心临时设备（{{ catalog.managed.length }}）</summary>
        <article v-for="row in catalog.managed" :key="row.device_id">
          <el-button class="right" @click="invite = row.device_id; secret = ''">填入编号</el-button>
          {{ row.name }} · {{ row.device_id }} · {{ row.state === 'RESERVED' ? '待认领' : '使用中' }}
          <div>{{ row.node_id }} · {{ row.expires_at }}</div>
        </article>
      </details>
      <h4>我的租约</h4>
      <p>申请后请及时交给同账号 Agent 保持心跳。到期或心跳超时将自动回收整组资源。</p>
      <el-input v-if="instruction" type="textarea" readonly :rows="3" :model-value="instruction" />
      <article v-for="l in catalog.leases" :key="l.lease_id">
        <strong>{{ l.name }} · {{ l.device_id }} · {{ l.purpose }}</strong>
        <div>{{ l.instructions }}</div>
        <div>{{ l.lease_id }} · 到期时间 {{ l.expires_at }} UTC</div>
        <div v-for="r in [...l.serial_channels, ...l.power_channels]" :key="r.resource_id">{{ line(r) }}</div>
        <el-button v-if="l.origin === 'web'" @click="request('handoff', { lease_id: l.lease_id })">复制给 Agent</el-button>
        <el-button @click="request('renew', { lease_id: l.lease_id, minutes })">续期 {{ minutes }} 分钟</el-button>
        <el-button type="danger" plain @click="release(l)">释放</el-button>
      </article>
      <el-input v-model="filter" clearable placeholder="筛选设备名、节点、通道或地址" />
      <h4>自由组合空闲资源</h4>
      <p>可单独申请串口或电源，最多选择三路 PowerCom。所有通道共用租约。</p>
      <el-checkbox-group v-model="selection" class="inventory">
        <el-checkbox v-for="r in catalog.resources.filter(r => matches(line(r)) || selection.includes(r.resource_id))"
          :key="r.resource_id" :value="r.resource_id">{{ line(r) }}</el-checkbox>
      </el-checkbox-group>
      <el-button type="primary" :disabled="!selection.length" @click="apply()">申请所选 {{ selection.length }} 项</el-button>
    </section>
  </el-dialog>
</template>

<style scoped>
.debug-res { max-height: 70vh; overflow: auto; padding: 0 12px; overflow-wrap: anywhere }
.controls { display: flex; align-items: center; flex-wrap: wrap; gap: 8px }
.controls .el-input { flex: 1; min-width: 140px }
article { padding: 12px 0; line-height: 1.7; border-top: 1px solid var(--el-border-color) }
.right { float: right }
.inventory { display: grid; max-height: 240px; overflow: auto; margin-bottom: 10px }
</style>
