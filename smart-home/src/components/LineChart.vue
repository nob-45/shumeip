<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

const props = defineProps({
  values: { type: Array, required: true },
  labels: { type: Array, required: true },
  min: { type: Number, default: 0 },
  max: { type: Number, default: 70 },
  ticks: { type: Number, default: 3 },
  unit: { type: String, default: '' },
  /* 悬浮提示里时间后缀，实时数据传入空字符串 */
  tooltipSuffix: { type: String, default: ':00' },
  height: { type: Number, default: 230 },
  /* 曲线配色：from（浅）→ via（主）→ to（深），面积图用 to 做渐变 */
  palette: {
    type: Object,
    default: () => ({ from: '#38bdf8', via: '#0284c7', to: '#0ea5e9' })
  }
})

const uid = `chart-${Math.random().toString(36).slice(2, 8)}`

const wrapRef = ref(null)
const width = ref(520)
let observer = null
let raf = null

onMounted(() => {
  if (!wrapRef.value || typeof ResizeObserver === 'undefined') return
  observer = new ResizeObserver((entries) => {
    const w = entries[0]?.contentRect?.width
    if (w) width.value = Math.max(220, Math.round(w))
  })
  observer.observe(wrapRef.value)
  width.value = Math.max(220, Math.round(wrapRef.value.getBoundingClientRect().width))
})

onBeforeUnmount(() => {
  observer?.disconnect()
  cancelAnimationFrame(raf)
})

const W = computed(() => width.value)
const H = computed(() => props.height)
const pad = computed(() => ({ top: 14, right: 10, bottom: 24, left: 30 }))

const plotW = computed(() => W.value - pad.value.left - pad.value.right)
const plotH = computed(() => H.value - pad.value.top - pad.value.bottom)

/* 归一化到 0–1，切换传感器时在这组比例上做插值，线条不会重新出现 */
const normalize = (v) =>
  props.max === props.min
    ? 0
    : (Math.min(Math.max(v, props.min), props.max) - props.min) / (props.max - props.min)

const display = ref(props.values.map((v) => normalize(v)))

function animateTo(target) {
  const from = display.value.slice()
  const start = performance.now()
  const duration = 520
  cancelAnimationFrame(raf)
  const tick = (now) => {
    const t = Math.min(1, (now - start) / duration)
    const ease = 1 - Math.pow(1 - t, 3)
    display.value = from.map((v, i) => v + (target[i] - v) * ease)
    if (t < 1) raf = requestAnimationFrame(tick)
  }
  raf = requestAnimationFrame(tick)
}

watch(
  () => [props.values.join('|'), props.min, props.max],
  () => {
    const target = props.values.map((v) => normalize(v))
    if (target.length !== display.value.length) {
      display.value = target
      return
    }
    animateTo(target)
  }
)

const points = computed(() =>
  display.value.map((n, i) => ({
    x: pad.value.left + (plotW.value * i) / Math.max(1, props.values.length - 1),
    y: pad.value.top + plotH.value - plotH.value * n,
    v: Math.round((props.min + n * (props.max - props.min)) * 10) / 10
  }))
)

const linePath = computed(() => {
  const p = points.value
  if (p.length < 2) return ''
  let d = `M ${p[0].x.toFixed(2)} ${p[0].y.toFixed(2)}`
  for (let i = 0; i < p.length - 1; i += 1) {
    const p0 = p[i - 1] || p[i]
    const p1 = p[i]
    const p2 = p[i + 1]
    const p3 = p[i + 2] || p2
    const t = 0.16
    const c1x = p1.x + (p2.x - p0.x) * t
    const c1y = p1.y + (p2.y - p0.y) * t
    const c2x = p2.x - (p3.x - p1.x) * t
    const c2y = p2.y - (p3.y - p1.y) * t
    d += ` C ${c1x.toFixed(2)} ${c1y.toFixed(2)}, ${c2x.toFixed(2)} ${c2y.toFixed(2)}, ${p2.x.toFixed(
      2
    )} ${p2.y.toFixed(2)}`
  }
  return d
})

const areaPath = computed(() => {
  const p = points.value
  if (!p.length) return ''
  const base = pad.value.top + plotH.value
  return `${linePath.value} L ${p[p.length - 1].x.toFixed(2)} ${base} L ${p[0].x.toFixed(2)} ${base} Z`
})

const yTicks = computed(() => {
  const step = (props.max - props.min) / props.ticks
  return Array.from({ length: props.ticks + 1 }, (_, i) => ({
    value: Math.round(props.min + step * i),
    y: pad.value.top + plotH.value - (plotH.value * i) / props.ticks
  }))
})

const xTicks = computed(() =>
  props.labels.map((label, i) => ({
    label,
    x: pad.value.left + (plotW.value * i) / Math.max(1, props.labels.length - 1)
  }))
)

const hoverIndex = ref(-1)
const svgRef = ref(null)

function onMove(event) {
  const svg = svgRef.value
  if (!svg) return
  const rect = svg.getBoundingClientRect()
  const xInView = ((event.clientX - rect.left) / rect.width) * W.value
  let nearest = 0
  let best = Infinity
  points.value.forEach((p, i) => {
    const dist = Math.abs(p.x - xInView)
    if (dist < best) {
      best = dist
      nearest = i
    }
  })
  hoverIndex.value = nearest
}

function onLeave() {
  hoverIndex.value = -1
}

const activePoint = computed(() => (hoverIndex.value >= 0 ? points.value[hoverIndex.value] : null))

const tooltipLeft = computed(() => {
  const p = activePoint.value
  if (!p) return 0
  return Math.min(Math.max(p.x, 46), W.value - 46)
})
</script>

<template>
  <div ref="wrapRef" class="relative w-full">
    <svg
      ref="svgRef"
      class="block max-w-full overflow-visible"
      :width="W"
      :height="H"
      :viewBox="`0 0 ${W} ${H}`"
      role="img"
      :aria-label="`趋势图，共 ${values.length} 个数据点`"
      @mousemove="onMove"
      @mouseleave="onLeave"
    >
      <defs>
        <linearGradient :id="`${uid}-area`" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" :stop-color="props.palette.to" stop-opacity="0.2" />
          <stop offset="55%" :stop-color="props.palette.to" stop-opacity="0.06" />
          <stop offset="100%" :stop-color="props.palette.to" stop-opacity="0" />
        </linearGradient>
        <linearGradient :id="`${uid}-stroke`" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0%" :stop-color="props.palette.from" />
          <stop offset="60%" :stop-color="props.palette.via" />
          <stop offset="100%" :stop-color="props.palette.to" />
        </linearGradient>
      </defs>

      <!-- 只保留极细的水平辅助线 -->
      <g>
        <line
          v-for="tick in yTicks"
          :key="`h-${tick.value}`"
          :x1="pad.left"
          :x2="W - pad.right"
          :y1="tick.y"
          :y2="tick.y"
          stroke="#f1f5f9"
          stroke-width="1"
        />
      </g>

      <g fill="#94a3b8" font-size="10" font-family="ui-monospace, SFMono-Regular, Menlo, monospace" text-anchor="end">
        <text
          v-for="tick in yTicks"
          :key="`yl-${tick.value}`"
          :x="pad.left - 8"
          :y="tick.y + 3.5"
        >
          {{ tick.value }}
        </text>
      </g>

      <!-- 只有面积 + 折线，不画数据点圆点 -->
      <path :d="areaPath" :fill="`url(#${uid}-area)`" />
      <path
        :d="linePath"
        fill="none"
        :stroke="`url(#${uid}-stroke)`"
        stroke-width="2.5"
        stroke-linecap="round"
        stroke-linejoin="round"
      />

      <g fill="#94a3b8" font-size="10" font-family="ui-monospace, SFMono-Regular, Menlo, monospace" text-anchor="middle">
        <text v-for="(tick, i) in xTicks" :key="`xl-${i}`" :x="tick.x" :y="H - 6">
          {{ tick.label }}
        </text>
      </g>

      <g v-if="activePoint" class="pointer-events-none">
        <line
          :x1="activePoint.x"
          :x2="activePoint.x"
          :y1="pad.top"
          :y2="pad.top + plotH"
          stroke="#cbd5e1"
          stroke-width="1"
          stroke-dasharray="3 4"
        />
      </g>
    </svg>

    <transition name="tip">
      <div
        v-if="activePoint"
        class="pointer-events-none absolute flex -translate-x-1/2 -translate-y-[135%] flex-col items-center gap-0.5 rounded-lg bg-slate-900 px-2.5 py-1.5 text-[11.5px] text-white shadow-lg"
        :style="{ left: `${tooltipLeft}px`, top: `${(activePoint.y / H) * 100}%` }"
      >
        <span class="font-mono font-bold tabular-nums">{{ activePoint.v }}{{ unit }}</span>
        <span class="text-[10px] text-slate-400">{{ labels[hoverIndex] }}{{ tooltipSuffix }}</span>
      </div>
    </transition>
  </div>
</template>

<style scoped>
.tip-enter-active,
.tip-leave-active {
  transition: opacity 0.15s ease;
}

.tip-enter-from,
.tip-leave-to {
  opacity: 0;
}
</style>
