import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { compile, createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'

test('设备详情指纹卡显示注册 SN，缺失时显示破折号', async () => {
  const source = readFileSync(new URL('../src/App.vue', import.meta.url), 'utf8')
  const card = source.split('v-else-if="devicePage"')[1].split('</el-card>')[0]
  assert.match(card, /<span>指纹<\/span>/)
  const [, template] = card.match(/<el-descriptions-item label="SN"[^>]*>(.*?)<\/el-descriptions-item>/)
  for (const sn of ['ABC123456', '', null, undefined]) {
    const devicePage = { device_id: 'dev_c8bafc5fa0', sn }
    const app = createSSRApp({ data: () => ({ devicePage }), render: compile(template) })
    assert.ok((await renderToString(app)).includes('>' + (sn || '—') + '</span>'))
  }
})
