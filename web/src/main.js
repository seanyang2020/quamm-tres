import { createApp } from 'vue'
import { installDelayedNativeTitle } from './delayed-title.js'

async function mount() {
  if (new URLSearchParams(location.search).has('feedback')) {
    const { default: FeedbackPage } = await import('./FeedbackPage.vue')
    installDelayedNativeTitle()
    createApp(FeedbackPage).mount('#app')
    return
  }
  const [{ default: ElementPlus, ElTooltip, ElDropdown }, { default: App }] = await Promise.all([
    import('element-plus'), import('./App.vue'), import('element-plus/dist/index.css')
  ])
  // 全局悬浮提示延迟：所有 el-tooltip（含表格溢出提示）与悬浮下拉菜单需停留满 1 秒才显示
  ElTooltip.setPropsDefaults?.({ showAfter: 1000 })
  ElDropdown.setPropsDefaults?.({ showTimeout: 1000 })
  installDelayedNativeTitle()
  createApp(App).use(ElementPlus).mount('#app')
}

mount()
