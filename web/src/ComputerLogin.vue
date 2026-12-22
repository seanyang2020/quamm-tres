<script setup>
import { ref, onMounted, onUnmounted } from 'vue'
import { assist, scanLink } from './loginAssist.js'

const emit = defineEmits(['login'])
const qr = ref(''), code = ref(''), check = ref(''), state = ref(''), error = ref('')
const remaining = ref(120)
let secret, deadline, timer, poll, generation = 0
const labels = { waiting: '等待手机扫描', scanned: '请在手机上确认登录', approved: '正在登录…',
  denied: '手机已拒绝登录', expired: '登录码已过期', cancelled: '已取消登录' }

function reset() {
  generation++
  clearInterval(timer)
  clearTimeout(poll)
  if (secret) assist('cancel', { secret }).catch(() => {})
  secret = null
  qr.value = code.value = check.value = ''
}
async function start() {
  reset()
  const current = generation
  state.value = 'loading'
  error.value = ''
  try {
    const [{ default: QRCode }, data] = await Promise.all([import('qrcode'), assist('create', {})])
    if (generation !== current) return
    secret = data.secret
    deadline = Date.now() + data.ttl * 1000
    remaining.value = data.ttl
    const url = await QRCode.toDataURL(scanLink(data.scan), { width: 440, margin: 4, color: {dark:'#102846'} })
    if (generation !== current) return
    qr.value = url
    code.value = data.code.slice(0,3) + ' ' + data.code.slice(3)
    check.value = data.check
    state.value = 'waiting'
    timer = setInterval(() => {
      remaining.value = Math.max(0, Math.ceil((deadline - Date.now()) / 1000))
      if (!remaining.value && state.value !== 'approved') {
        state.value = 'expired'
        reset()
      }
    }, 500)
    poll = setTimeout(() => update(current), 1500)
  } catch (e) {
    if (current === generation) { error.value = e.message; state.value = 'error' }
  }
}
async function update(current) {
  try {
    const result = await assist('status', { secret })
    if (current !== generation) return
    state.value = result.state
    error.value = ''
    if (result.state === 'approved') {
      await assist('exchange', { secret })
      secret = null
      if (current === generation) emit('login')
      return
    }
    if (!['waiting','scanned'].includes(result.state)) { reset(); return }
  } catch (e) {
    if (current !== generation) return
    if (state.value === 'approved' || e.status) {
      reset()
      state.value = 'error'
      error.value = e.message
      return
    }
    error.value = '网络连接中断，正在重试…'
  }
  poll = setTimeout(() => update(current), 1500)
}
onMounted(start)
onUnmounted(reset)
</script>

<template>
  <div class="computer-login">
    <p>使用微信、手机相机或 TRES「扫一扫」</p>
    <div class="qr">
      <img v-if="qr && state==='waiting'" :src="qr" alt="TRES 登录二维码">
      <template v-else-if="state==='scanned' || state==='approved'">
        <span>核对手机上的数字</span><strong>{{ check }}</strong>
      </template>
      <span v-else-if="state==='loading'">正在生成登录码…</span>
      <button v-else @click="start">↻ 刷新登录码</button>
    </div>
    <div role="status" :class="{warn: error}">{{ error || labels[state] }}
      <span v-if="qr"> · {{ Math.floor(remaining/60) }}:{{ String(remaining%60).padStart(2,'0') }}</span>
    </div>
    <div v-if="state==='waiting'" class="backup">
      <span>无法扫码？在手机 TRES「扫一扫 → 数字码」输入</span>
      <b>{{ code }}</b>
    </div>
    <p v-else-if="state==='scanned'">请勿将校验数字告诉其他人</p>
  </div>
</template>

<style scoped>
.computer-login{text-align:center;font-size:14px;color:#244565}
p{line-height:1.7;color:#52667e}
.qr{width:200px;height:200px;margin:16px auto;border:1px solid #dae4f0;border-radius:16px;overflow:hidden;display:flex;flex-direction:column;align-items:center;justify-content:center;box-shadow:0 4px 14px #1639530a}
img{width:100%}
strong{font:700 42px/1.8 monospace;letter-spacing:6px;color:#155ebb}
button{border:0;cursor:pointer;border-radius:8px;padding:12px 16px;font-size:15px;color:#165aba;background:#eaf3ff}
.backup{border-radius:10px;background:#f1f6fc;margin-top:18px;padding:12px 8px;font-size:13px}
b{display:block;margin-top:5px;font:600 24px monospace;letter-spacing:3px}
.warn{color:#b43829}
</style>
