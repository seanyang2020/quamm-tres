<script setup>
import { ref, onMounted, onUnmounted } from 'vue'
import { appUrl } from './appBase.js'

const desk = new URLSearchParams(location.search).get('feedback') === 'desk'
const ticket = new URLSearchParams(location.hash.slice(1)).get('ticket')
if (desk) history.replaceState(null, '', location.pathname + location.search)
document.title = '问题反馈 · Quamm TRES'
const types = { bug: '遇到问题', improvement: '改进建议', question: '使用疑问', praise: '点赞鼓励' }
const category = ref('bug'), content = ref(''), logs = ref(''), pictures = ref([])
const picker = ref(), busy = ref(false), reading = ref(false), receipt = ref('')
const error = ref(desk && !ticket ? '请从 DeskSerialHub 的 ☰ 菜单重新打开问题反馈。' : '')
const preview = ref(''), dialog = ref(), dragging = ref(false)
const home = appUrl('', location.pathname)
const mb = 1024 * 1024

function paste(event) {
  const files = Array.from(event.clipboardData?.files || [])
  if (files.length && !receipt.value) {
    event.preventDefault()
    add(files)
    return
  }
  const field = event.target
  if (field instanceof HTMLTextAreaElement && field.maxLength > 0) {
    const remaining = field.maxLength - field.value.length + field.selectionEnd - field.selectionStart
    const text = event.clipboardData?.getData('text/plain') || ''
    if (text.length > remaining) {
      event.preventDefault()
      error.value = '粘贴内容过长，本次未插入。请选取关键片段，还能填写 ' + remaining + ' 字。'
    } else if (!desk || ticket) {
      error.value = ''
    }
  }
}
function guard(event) {
  if (!receipt.value && (content.value || logs.value || pictures.value.length)) {
    event.preventDefault()
    event.returnValue = ''
  }
}
onMounted(() => {
  window.addEventListener('paste', paste)
  window.addEventListener('beforeunload', guard)
})
onUnmounted(() => {
  window.removeEventListener('paste', paste)
  window.removeEventListener('beforeunload', guard)
})
async function add(files) {
  dragging.value = false
  if (reading.value || busy.value) return
  reading.value = true
  error.value = ''
  try {
    for (const file of Array.from(files)) {
      if (pictures.value.length >= 4) throw Error('最多添加 4 张截图。')
      if (!['image/jpeg','image/png','image/webp'].includes(file.type)) throw Error('请选择 PNG、JPEG 或 WebP 图片。')
      if (file.size > 3 * mb || pictures.value.reduce((n,p) => n + p.size, file.size) > 6 * mb)
        throw Error('单张截图不能超过 3 MB，合计不能超过 6 MB。')
      const url = await new Promise((resolve, reject) => {
        const reader = new FileReader()
        reader.onload = () => resolve(reader.result)
        reader.onerror = () => reject(Error('无法读取图片，请重新选择。'))
        reader.readAsDataURL(file)
      })
      pictures.value.push({ url, size: file.size })
    }
  } catch (e) { error.value = e.message }
  finally { reading.value = false; picker.value.value = '' }
}
async function send() {
  if (reading.value || busy.value || receipt.value) return
  if (!content.value.trim()) { error.value = '请填写问题描述。'; return }
  busy.value = true
  error.value = ''
  try {
    const response = await fetch(appUrl('api/feedback', location.pathname), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ category: category.value, content: content.value.trim(), logs: logs.value,
        images: pictures.value.map(p => p.url), ticket: desk ? ticket : null })
    })
    const result = await response.json().catch(() => ({}))
    if (!response.ok || !result.feedback_id) {
      throw Error(typeof result.detail === 'string' ? result.detail :
        response.status === 413 ? '附件过大，请减少截图后重试。' : '提交失败，请检查内容后重试。')
    }
    receipt.value = result.feedback_id
    content.value = logs.value = preview.value = ''
    pictures.value = []
  } catch (e) { error.value = e instanceof TypeError ? '暂时无法连接 TRES，内容已保留在本页，请稍后重试。' : e.message }
  finally { busy.value = false }
}
</script>

<template>
  <main class="fb">
    <header><strong><span>Q</span> Quamm TRES</strong><a v-if="!desk" :href="home">返回控制台 ↗</a><small v-else>单次反馈 · 入口有效期 30 分钟</small></header>
    <section v-if="receipt" class="success">
      <b>✓</b><h1>反馈已提交</h1><p>感谢你的反馈。管理员可以通过以下编号查看详情。</p>
      <code>{{ receipt }}</code><p>现在可以关闭此页。</p>
    </section>
    <form v-else @submit.prevent="send">
      <div class="heading"><h1>问题反馈</h1><small>来自 {{ desk ? 'DeskSerialHub' : 'TRES 控制台' }}</small></div>
      <fieldset :disabled="busy">
        <legend>反馈类型</legend>
        <div class="choices"><button v-for="(name,key) in types" :key="key" type="button"
          :aria-pressed="category === key" @click="category = key">{{ name }}</button></div>
        <label for="desc">问题描述 <em>*</em><small>{{ content.length }} / 4000</small></label>
        <textarea id="desc" v-model="content" required maxlength="4000" rows="5"
          placeholder="你在做什么？遇到了什么情况？也可以告诉我们你希望怎样改进。"></textarea>
        <label>截图 <small>可选 · {{ pictures.length }} / 4</small></label>
        <input ref="picker" type="file" accept="image/png,image/jpeg,image/webp" multiple hidden @change="add($event.target.files)">
        <button type="button" class="drop" :class="{ dragging }" @click="picker.click()"
          @dragover.prevent="dragging = true" @dragleave="dragging = false" @drop.prevent="add($event.dataTransfer.files)">
          <strong>＋ 选择截图</strong>，也可以拖放或直接粘贴
          <small>PNG、JPEG、WebP · 每张最多 3 MB，共 6 MB</small>
        </button>
        <div v-if="pictures.length" class="thumbs">
          <div v-for="(p,i) in pictures" :key="i">
            <button type="button" @click="preview = p.url; dialog.showModal()"><img :src="p.url" :alt="'预览截图 ' + (i+1)"></button>
            <button type="button" class="remove" :aria-label="'移除截图 ' + (i+1)" @click="pictures.splice(i,1)">×</button>
          </div>
        </div>
        <label for="logs">相关日志 <small>可选 · {{ logs.length }} / 50000</small></label>
        <textarea id="logs" v-model="logs" maxlength="50000" rows="4" spellcheck="false" placeholder="粘贴出错前后的日志，保留时间和错误信息。"></textarea>
      </fieldset>
      <p v-if="error" role="alert">{{ error }}</p>
      <footer><small>仅管理员可查看。提交前请遮盖密码、令牌等敏感信息。</small>
        <button class="send" :disabled="busy || reading || (desk && !ticket)">{{ busy ? '提交中…' : '提交反馈' }}</button>
      </footer>
    </form>
    <dialog ref="dialog" @click="dialog.close()"><img :src="preview || undefined" alt="截图预览"><button>关闭</button></dialog>
  </main>
</template>

<style scoped>
.fb{height:100%;overflow:auto;background:#f3f6fa;color:#1c314b;font:14px/1.55 system-ui,"Microsoft YaHei",sans-serif}
.fb *{box-sizing:border-box}
header,.heading,footer{display:flex;align-items:center;justify-content:space-between;gap:12px}
header{height:60px;background:white;border-bottom:1px solid #dae3ef;padding:0 max(5%,calc((100% - 960px)/2));font-size:16px}
header span,.success b{display:inline-grid;place-items:center;background:#1963cc;color:white;border-radius:9px;width:30px;height:30px;margin-right:6px}
a,.drop strong{color:#175dc0;text-decoration:none;font-size:14px}
form,section{max-width:730px;margin:28px auto;padding:26px 34px;background:white;border:1px solid #dce5ef;border-radius:16px;box-shadow:0 8px 32px #18335308}
h1{font-size:24px;margin:0}
.heading small{background:#eef5ff;color:#285d9b;padding:4px 10px;border-radius:16px}
fieldset{margin:20px 0 0;padding:0;border:0;min-width:0}
label,legend{display:block;font-weight:600;margin-bottom:7px;padding:0}
label{margin-top:18px}
em,[role=alert]{color:#bf3027}
small{font-size:13px;color:#576b83;font-weight:400}
label small{float:right}
.choices,.thumbs{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}
button,textarea{font:inherit;color:inherit;border:1px solid #cdd8e6;background:white;border-radius:8px;padding:9px;cursor:pointer}
button:hover,button[aria-pressed=true],.dragging{border-color:#2872da;color:#155abe;background:#eff6ff}
button[aria-pressed=true]{font-weight:600}
textarea{width:100%;display:block;resize:vertical;cursor:text;padding:12px}
#logs{font:13px/1.5 ui-monospace,Consolas,monospace;background:#f8fafc}
:focus-visible{outline:2px solid #4383e0;outline-offset:2px}
.drop{width:100%;border-style:dashed;padding:14px;background:#f8fbff;color:#526982}
.drop small{display:block;margin-top:3px}
.thumbs{margin-top:12px}
.thumbs div{position:relative}
.thumbs button:first-child,.thumbs img{display:block;width:100%;height:82px;object-fit:contain;padding:0}
.remove{position:absolute;right:-5px;top:-5px;border-radius:50%;padding:0;width:24px;height:24px}
footer{margin-top:20px;border-top:1px solid #e5ebf2;padding-top:18px}
.send{background:#1864cf;color:white;padding:10px 25px;border:0;font-weight:600;white-space:nowrap}
.send:hover{background:#124fa7;color:white}
.send:disabled{opacity:.55;cursor:default}
.success{text-align:center;padding:54px 20px}
.success b{background:#088063;width:44px;height:44px;font-size:24px;border-radius:50%;margin:0 0 12px}
code{font-size:18px;color:#175dc0}
dialog{border:0;border-radius:10px;text-align:center}
dialog img{max-width:84vw;max-height:76vh;display:block;margin-bottom:10px}
dialog::backdrop{background:#152738aa}
@media(max-width:760px){form,section{margin:12px;padding:18px}.choices{grid-template-columns:repeat(2,1fr)}footer{flex-direction:column}.send{width:100%}}
</style>
