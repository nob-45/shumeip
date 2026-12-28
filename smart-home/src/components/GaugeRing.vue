<script setup>
import { computed } from 'vue'

const props = defineProps({
  value: { type: Number, default: 0 },
  max: { type: Number, default: 100 },
  size: { type: Number, default: 220 },
  thickness: { type: Number, default: 13 },
  pre: { type: String, default: '' },
  suffix: { type: String, default: '%' },
  label: { type: String, default: '' },
  tone: { type: String, default: 'brand' }
})

const uid = `gauge-${Math.random().toString(36).slice(2, 7)}`

const radius = computed(() => props.size / 2 - props.thickness / 2 - 6)
const circumference = computed(() => 2 * Math.PI * radius.value)
const ratio = computed(() => Math.min(Math.max(props.value / props.max, 0), 1))
const dash = computed(
  () => `${(circumference.value * ratio.value).toFixed(2)} ${circumference.value.toFixed(2)}`
)
const center = computed(() => props.size / 2)

const colors = computed(() => {
  if (props.tone === 'ok') return ['#a7f3d0', '#10b981']
  if (props.tone === 'warn') return ['#fde68a', '#f59e0b']
  return ['#7dd3fc', '#0ea5e9']
})
</script>

<template>
  <div class="relative grid flex-none place-items-center" :style="{ width: `${size}px`, height: `${size}px` }">
    <div
      class="absolute inset-[7%] rounded-full bg-white shadow-[inset_0_1px_2px_#fff,0_10px_30px_-12px_rgba(14,165,233,0.35)]"
    ></div>

    <svg
      :viewBox="`0 0 ${size} ${size}`"
      class="relative h-full w-full"
      role="img"
      :aria-label="`${label || '进度'} ${value}${suffix}`"
    >
      <defs>
        <linearGradient :id="uid" x1="0" y1="1" x2="1" y2="0">
          <stop offset="0%" :stop-color="colors[0]" />
          <stop offset="100%" :stop-color="colors[1]" />
        </linearGradient>
      </defs>
      <circle
        :cx="center"
        :cy="center"
        :r="radius"
        fill="none"
        stroke="#f1f5f9"
        :stroke-width="thickness"
      />
      <circle
        :cx="center"
        :cy="center"
        :r="radius"
        fill="none"
        :stroke="`url(#${uid})`"
        :stroke-width="thickness"
        stroke-linecap="round"
        :stroke-dasharray="dash"
        :transform="`rotate(-90 ${center} ${center})`"
        class="transition-[stroke-dasharray] duration-700 ease-out"
      />
    </svg>

    <div class="absolute inset-0 flex flex-col items-center justify-center gap-1">
      <span v-if="pre" class="text-[11px] font-medium uppercase tracking-[0.12em] text-slate-400">
        {{ pre }}
      </span>
      <span class="num text-5xl leading-none text-slate-900">
        {{ value }}<span class="ml-0.5 text-2xl font-semibold text-slate-400">{{ suffix }}</span>
      </span>
      <span v-if="label" class="text-[11px] text-slate-400">{{ label }}</span>
    </div>
  </div>
</template>
