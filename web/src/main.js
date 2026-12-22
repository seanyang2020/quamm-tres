import { createApp } from 'vue'

async function mount() {
  if (new URLSearchParams(location.search).has('feedback')) {
    const { default: FeedbackPage } = await import('./FeedbackPage.vue')
    createApp(FeedbackPage).mount('#app')
    return
  }
  const [{ default: ElementPlus }, { default: App }] = await Promise.all([
    import('element-plus'), import('./App.vue'), import('element-plus/dist/index.css')
  ])
  createApp(App).use(ElementPlus).mount('#app')
}

mount()
