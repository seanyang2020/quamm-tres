<script setup>
import { computed } from 'vue'
import { ElMessage } from 'element-plus'
import { shortId } from './scheduleIds.js'

const props = defineProps({
  id: { type: String, default: '' },
  // lease = 租约编号（固定 12ch）；device = 设备编号（固定 14ch）
  kind: { type: String, default: 'device' },
  link: { type: Boolean, default: false },
  placeholder: { type: String, default: '-' },
})
const emit = defineEmits(['open'])
const text = computed(() => (props.id ? shortId(props.id, props.kind) : props.placeholder))
const width = computed(() => (props.kind === 'lease' ? 12 : 14) + 'ch')

async function copy() {
  try {
    await navigator.clipboard.writeText(props.id)
    ElMessage.success('已复制完整编号')
  } catch {
    ElMessage.warning('请手动复制完整编号')
  }
}
</script>

<template>
  <el-tooltip placement="top" :disabled="!id">
    <template #content>
      <span class="entity-id-tip">{{ id }}<el-button link type="primary" size="small" @click.stop="copy">复制</el-button></span>
    </template>
    <el-link v-if="link && id" type="primary" :underline="false" class="entity-id is-link" :style="{ width }"
      @click="emit('open')">{{ text }}</el-link>
    <span v-else class="entity-id" :style="{ width }">{{ text }}</span>
  </el-tooltip>
</template>

<style scoped>
.entity-id {
  display: inline-block; flex: 0 0 auto; vertical-align: bottom;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.entity-id.is-link { justify-content: flex-start; }
.entity-id-tip { white-space: nowrap; }
</style>