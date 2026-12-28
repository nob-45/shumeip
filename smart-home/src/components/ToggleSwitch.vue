<script setup>
import { computed } from 'vue'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  label: { type: String, default: '' },
  hint: { type: String, default: '' },
  disabled: { type: Boolean, default: false }
})

const emit = defineEmits(['update:modelValue'])

const on = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v)
})
</script>

<template>
  <label
    class="flex cursor-pointer items-center justify-between gap-4 py-2"
    :class="{ 'cursor-not-allowed opacity-50': disabled }"
  >
    <span class="flex min-w-0 flex-col gap-0.5">
      <span class="text-[13px] font-medium text-slate-700">{{ label }}</span>
      <span v-if="hint" class="text-[11px] text-slate-400">{{ hint }}</span>
    </span>
    <button
      class="relative h-6 w-10 flex-none rounded-full transition-colors duration-200"
      :class="on ? 'bg-sky-500' : 'bg-slate-200'"
      type="button"
      role="switch"
      :aria-checked="on"
      :aria-label="label"
      :disabled="disabled"
      @click="on = !on"
    >
      <span
        class="absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-white shadow-sm transition-transform duration-200"
        :class="on ? 'translate-x-4' : 'translate-x-0'"
      ></span>
    </button>
  </label>
</template>
