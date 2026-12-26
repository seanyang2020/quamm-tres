<script setup>
import { computed, ref, nextTick, onMounted, onUnmounted } from 'vue'
import { assist, loginDigits, scanValue } from './loginAssist.js'

const emit = defineEmits(['link-read'])
const props = defineProps({ email: String, role: String, fromLink: Boolean })
onMounted(() => {
  if (!props.fromLink) return
  const value = scanValue(location.href)
  // 先完成手机登录，再清理临时链接，允许登录前刷新或从微信转到系统浏览器。
  history.replaceState(history.state, '', location.pathname)
  emit('link-read')
  modal.value.showModal()
  if (value) {
    change('loading')
    lookup(value)
  } else {
    change('number')
    error.value = '链接不完整，请输入电脑上的六位数字码。'
  }
})
const modal = ref(), video = ref(), album = ref(), mode = ref(''), error = ref('')
const pending = ref(null), hours = ref(1), code = ref(''), busy = ref(false)
const digits = computed(() => loginDigits(code.value))
const validCode = computed(() => /^[0-9]{6}$/.test(digits.value))
const cameraHint = ref(''), capture = ref()
// 只探测能力，不在非安全页面调用 getUserMedia。
const liveScanSupported = !!(window.isSecureContext && navigator.mediaDevices?.getUserMedia)
function submitNumber() {
  if (validCode.value && mode.value === 'number') lookup(digits.value)
}
const sessions = ref([]), left = ref(0)
let stream, frame, timer, epoch = 0
function stop() {
  epoch++
  clearTimeout(frame)
  clearInterval(timer)
  stream?.getTracks().forEach(t => t.stop())
  stream = null
}
function change(page) {
  stop()
  mode.value = page
  cameraHint.value = ''
  error.value = ''
  busy.value = false
}
function close() {
  if (pending.value) assist('confirm', { id:pending.value.id, approve:false }).catch(() => {})
  pending.value = null
  code.value = ''
  change('')
}
onUnmounted(close)
async function lookup(value) {
  if (busy.value) return
  stop()
  const current = epoch
  busy.value = true
  error.value = ''
  try {
    const data = await assist('scan',{value})
    if (current !== epoch) {
      assist('confirm', { id:data.id, approve:false }).catch(() => {})
      return
    }
    pending.value = data
    hours.value = 1
    code.value = ''
    change('confirm')
    left.value = data.ttl
    const until = Date.now() + data.ttl * 1000
    timer = setInterval(() => {
      left.value = Math.max(0, Math.ceil((until - Date.now())/1000))
      if (!left.value) {
        pending.value = null
        change('number')
        error.value = '已过期，请刷新电脑登录码。'
      }
    }, 500)
  } catch (e) {
    if (current !== epoch) return
    change('number')
    error.value = e.status === 404 ? '登录码已过期或已使用。请刷新电脑登录码，在这里输入新的六位数字。' : e.message
  }
}
const canvas = document.createElement('canvas')
const ctx = canvas.getContext('2d', {willReadFrequently:true})
function decode(jsQR, source, w, h) {
  const scale = Math.min(1, 1440 / Math.max(w,h))
  canvas.width = w * scale
  canvas.height = h * scale
  ctx.drawImage(source,0,0,canvas.width,canvas.height)
  const image = ctx.getImageData(0,0,canvas.width,canvas.height)
  const result = jsQR(image.data, image.width, image.height)
  if (!result) return false
  const value = scanValue(result.data)
  if (!value)
    throw Error('请扫描电脑上 TRES 登录页的二维码。')
  lookup(value)
  return true
}
async function camera() {
  if (!liveScanSupported) {
    change('number')
    return
  }
  change('camera')
  const current = epoch
  try {
    await nextTick()
    if (current !== epoch) return
    const media = await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'}},audio:false})
    if (current !== epoch) { media.getTracks().forEach(t=>t.stop()); return }
    stream = media
    video.value.srcObject = media
    await video.value.play()
    const {default: jsQR} = await import('jsqr')
    function tick() {
      if (current !== epoch) return
      const el = video.value
      try {
        if (el?.readyState >= 2 && decode(jsQR, el, el.videoWidth, el.videoHeight)) return
      } catch(e) { error.value = e.message }
      frame = setTimeout(tick,250)
    }
    tick()
  } catch {
    if (current !== epoch) return
    stop()
    cameraHint.value = '无法打开相机。请检查相机权限，或拍照、从相册选择二维码。'
  }
}
async function fromAlbum(event) {
  const file = event.target.files[0]
  if (!file) return
  event.target.value = ''
  const usingCamera = mode.value === 'camera'
  change(mode.value)
  if (usingCamera) cameraHint.value = '可重新拍照或从相册选择二维码。'
  busy.value = true
  const current = epoch
  const url = URL.createObjectURL(file)
  try {
    const img = new Image()
    img.src = url
    const [{default: jsQR}] = await Promise.all([import('jsqr'),img.decode()])
    if (current !== epoch) return
    busy.value = false
    if (!decode(jsQR, img, img.naturalWidth, img.naturalHeight)) error.value = '没有识别到二维码，请换一张图片。'
  } catch(e) {
    if (current === epoch) { error.value = e.message; busy.value = false }
  } finally { URL.revokeObjectURL(url) }
}
async function decide(approve) {
  if (!pending.value || busy.value) return
  const current = epoch
  busy.value = true
  try {
    await assist('confirm', {id:pending.value.id, hours:hours.value, approve})
    if (current !== epoch) return
    pending.value = null
    change(approve ? 'done':'denied')
  } catch(e) {
    if (current === epoch) { error.value = e.message; busy.value = false }
  }
}
async function manage(id) {
  change('sessions')
  const current = epoch
  busy.value = true
  try {
    if (id) await assist('sessions/'+id+'/revoke',{})
    const rows = await assist('sessions')
    if (current === epoch) sessions.value = rows
  } catch(e) { if (current === epoch) error.value = e.message }
  finally { if (current === epoch) busy.value = false }
}
function open() {
  modal.value.showModal()
  if (liveScanSupported) camera()
  else change('number')
}
</script>

<template>
  <button class="scan-open" @click="open">
    <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
      <path d="M3 9V4h6M15 4h6v5M21 15v5h-6M9 20H3v-5M2 12h20"/>
    </svg>扫一扫
  </button>
  <dialog ref="modal" @close="close" class="assist">
    <header><b>{{ mode==='sessions'?'已授权电脑':mode==='confirm'?(pending?.client==='QMFlash Windows'?'授权 QMFlash':'确认电脑登录'):'电脑登录协助' }}</b>
      <button aria-label="关闭" @click="modal.close()">×</button>
    </header>
    <p v-if="mode==='loading'" role="status">正在读取电脑登录请求…</p>
    <template v-else-if="['camera','number'].includes(mode)">
      <nav v-if="liveScanSupported">
        <button :class="{on:mode==='camera'}" @click="camera">扫码</button>
        <button :class="{on:mode==='number'}" @click="change('number')">数字码</button>
      </nav>
      <template v-if="mode==='camera'">
        <template v-if="cameraHint">
          <p role="status">{{ cameraHint }}</p>
          <button class="primary" :disabled="busy" @click="capture.click()">拍照识别二维码</button>
          <button class="link" :disabled="busy" @click="camera">重试实时扫码</button>
        </template>
        <template v-else>
          <div class="lens"><video ref="video" muted autoplay playsinline></video></div>
          <p>扫描 TRES 电脑登录页的二维码</p>
        </template>
      </template>
      <form v-else @submit.prevent="submitNumber">
        <p>输入 TRES 电脑登录页的 6 位数字码</p>
        <input v-model="code" aria-label="六位数字码" aria-describedby="assist-digits"
          type="text" inputmode="numeric" autocomplete="one-time-code" maxlength="32"
          autocorrect="off" :spellcheck="false" placeholder="6 位数字" :readonly="busy" @input="error = ''">
        <small id="assist-digits" role="status">{{ /[^0-9]/.test(digits) || digits.length > 6
          ? '请输入恰好 6 位数字' : '已输入 ' + digits.length + ' / 6 位' }}</small>
        <button class="primary" :disabled="!validCode || busy">下一步</button>
        <button v-if="!liveScanSupported" type="button" class="link" :disabled="busy" @click="capture.click()">拍照识别二维码</button>
      </form>
      <input hidden type="file" capture="environment" accept="image/*" ref="capture" @change="fromAlbum">
      <input hidden type="file" ref="album" accept="image/*" @change="fromAlbum">
      <button class="link" :disabled="busy" @click="album.click()">从相册识别</button>
      <button class="link" @click="manage()">已授权电脑</button>
    </template>
    <template v-else-if="mode==='confirm'">
      <div class="match">请核对电脑上的数字<strong>{{ pending.check }}</strong>剩余 {{ left }} 秒</div>
      <dl><dt>登录账号</dt><dd>{{ email }}</dd><dt>登录设备</dt><dd>{{ pending.client }}</dd><dt>网络地址</dt><dd>{{ pending.address }}</dd></dl>
      <nav><button v-for="h in [1,8]" :key="h" :class="{on:hours===h}" @click="hours=h">{{ h }} 小时</button></nav>
      <button v-if="pending.client==='QMFlash Windows'" class="remember" :aria-pressed="hours===720"
              :disabled="busy" @click="hours=hours===720?1:720">{{ hours===720?'✓ ':'' }}记住这台电脑 30 天</button>
      <p v-if="hours===720">请仅在个人电脑使用。Windows 将加密保存授权，退出重开仍可使用。原凭据失效时授权也会失效。</p>
      <p v-if="pending.client==='QMFlash Windows'">允许这台电脑枚举、申请和使用你的串口下载固件，可能覆盖设备数据。不会授予管理权限。请核对数字和地址，授权可在“已授权电脑”撤销。</p>
      <p v-else>仅授权你面前的电脑。电脑将获得你的{{ role === 'admin' ? '管理员' : '普通用户' }}权限，但不能查看或生成长期 Token，也不能授权其他设备。</p>
      <button class="primary" :disabled="busy || !left" @click="decide(true)">{{ pending.client==='QMFlash Windows'? (hours===720?'授权此电脑下载 30 天':'允许串口下载'):'确认登录' }}</button>
      <button :disabled="busy" @click="decide(false)">拒绝登录</button>
    </template>
    <template v-else-if="mode==='sessions'">
      <p v-if="busy">正在更新…</p>
      <p v-else-if="!sessions.length && !error">没有正在使用的临时会话</p>
      <div class="session" v-for="row in sessions" :key="row.id">
        <b>{{ row.client }}</b><br>{{ row.address }}<br>{{ new Date(row.expires).toLocaleString() }} 到期
        <button :disabled="busy" @click="manage(row.id)">退出此电脑</button>
      </div>
      <button @click="manage()">刷新</button><button @click="change('number')">返回</button>
    </template>
    <template v-else-if="mode">
      <h3>{{ mode==='done'?'已确认，请返回电脑':'已拒绝本次登录' }}</h3>
      <button class="primary" @click="modal.close()">完成</button>
    </template>
    <p role="alert" v-if="error">{{ error }}</p>
  </dialog>
</template>

<style scoped>
.scan-open{position:fixed;top:10px;right:12px;z-index:1000;display:flex;align-items:center;gap:6px;border:0;border-radius:10px;background:#1763cb;color:#fff;padding:10px 14px;box-shadow:0 3px 12px #00347729;font-size:15px}
.assist{width:min(410px,94vw);box-sizing:border-box;max-height:93dvh;padding:20px;border:none;border-radius:20px;color:#192f4e;text-align:center;font:15px/1.55 system-ui,sans-serif;overflow:auto}
.assist::backdrop{background:#101e36aa}
header,nav{display:flex;align-items:center;justify-content:space-between}
header{font-size:18px;margin-bottom:16px}
.assist button{border:0;background:none;color:#1c5ab5;font:inherit;padding:11px;cursor:pointer;border-radius:10px}
header button{font-size:26px!important;padding:0 6px!important;color:#567!important}
nav{background:#eef3f9;border-radius:12px;padding:4px}
nav button{flex:1;color:#52647a!important;padding:7px!important}
nav .on{background:white;color:#145abb!important;box-shadow:0 2px 5px #18395a18}
.lens{overflow:hidden;background:#132235;border-radius:14px;aspect-ratio:1;margin:18px auto 0;max-width:280px}
video{width:100%;height:100%;object-fit:cover}
p{font-size:14px;color:#566a82}
.assist .primary{display:block;width:100%;color:white;background:#1662cd;font-weight:600;margin-top:14px}
form .link{display:block;width:100%}
button:disabled{opacity:.5}
#assist-digits{display:block;margin-top:6px;color:#52647a}
input[type=text]{width:100%;box-sizing:border-box;padding:14px;border:1px solid #a6bcd5;border-radius:10px;text-align:center;letter-spacing:6px;font:600 26px monospace;color:#23496e}
.match{background:#edf6ff;color:#315983;border-radius:14px;padding:14px}
strong{display:block;letter-spacing:7px;font:700 44px/1.45 monospace;color:#1355aa}
dl{display:grid;grid-template-columns:auto 1fr;gap:10px;text-align:left}
dt{color:#5d7088}
dd{text-align:right;margin:0;overflow-wrap:anywhere}
.session{padding:14px;border-bottom:1px solid #e2eaf3}
.session button{display:block;margin:auto;color:#b32626}
[role=alert]{color:#a53d1c}
.remember[aria-pressed="true"] { border: 2px solid #135bb8; background:#e5f1ff; color:#104b91; font-weight:600; }
</style>
