<script setup>
import { computed } from 'vue'
import { displayDeviceName } from './scheduleIds.js'

const props = defineProps({
  name: { type: String, default: '' },
  deviceId: { type: String, default: '' },
  virtual: { type: Boolean, default: false },
  link: { type: Boolean, default: false },
  maxWidth: { type: String, default: '160px' },
})
const emit = defineEmits(['open'])
const label = computed(() => displayDeviceName(props.name, props.deviceId, props.virtual))
</script>

<template>
  <el-tooltip placement="top" :content="label">
    <el-link v-if="link" type="primary" :underline="false" class="entity-name is-link"
      :style="{ maxWidth }" @click="emit('open')">{{ label }}</el-link>
    <span v-else class="entity-name" :style="{ maxWidth }">{{ label }}</span>
  </el-tooltip>
</template>

<style scoped>
.entity-name {
  display: inline-block; vertical-align: bottom;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.entity-name.is-link { justify-content: flex-start; }
</style>