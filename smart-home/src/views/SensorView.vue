<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import PanelCard from '../components/PanelCard.vue'
import LineChart from '../components/LineChart.vue'
import GaugeRing from '../components/GaugeRing.vue'
import AlertList from '../components/AlertList.vue'
import PresenceRadar from '../components/PresenceRadar.vue'
import {
  heartRate as mockHeartRate,
  presence as mockPresence,
  sensorAlerts,
  sensorList as mockSensorList,
  sensorSeries as mockSeries
} from '../data/mock'
import { useLiveFeed } from '../composables/useLiveFeed'

/* —— 实时数据（树莓派 WebSocket 推送，断线时回退到内置样例值） —— */
const { state: live, history } = useLiveFeed()

const online = computed(() => Boolean(live.connected && live.sensors))
const liveData = computed(() => live.sensors || {})
const num = (value, fallback = 0) => {
  const n = Number(value)
  return Number.isFinite(n) ? n : fallback
}
const fmt = (value, digits = 0) => num(value).toFixed(digits)
const clampPct = (value) => Math.min(100, Math.max(0, num(value)))
const trendOf = (values, digits = 1) => {
  if (!values.length) return '实时'
  if (values.length < 2) return '—'
  const delta = values[values.length - 1] - values[values.length - 2]
  if (Math.abs(delta) < 0.5 * 10 ** -digits) return '持平'
  return `${delta > 0 ? '+' : ''}${delta.toFixed(digits)}`
}
function formatDuration(seconds) {
  const total = Math.max(0, Math.round(num(seconds)))
  if (total < 60) return `${total} 秒`
  const m = Math.floor(total / 60)
  const s = total % 60
  return s ? `${m} 分 ${s} 秒` : `${m} 分钟`
}

const temperature = computed(() => (online.value ? num(liveData.value.temperature_c, 23.4) : 23.4))
const humidity = computed(() => (online.value ? num(liveData.value.humidity_pct, 47) : 47))
const coLevel = computed(() => (online.value ? num(liveData.value.co_ppm, 0) : 0))
const waterPct = computed(() => (online.value ? num(liveData.value.water_level_pct, 0) : 72))
const waterLiters = computed(() => (online.value ? num(liveData.value.water_tank_l, 0) : 12.4))

const liveSource = computed(() => {
  const data = live.sensors || {}
  const real = data.source === 'hardware'
  const missing = (live.hello?.config?.hardware?.missing || []).map((item) => item.device)
  return {
    real,
    label: !online.value ? '未连接' : '实时数据',
    missingText: missing.length ? `未接入：${missing.join('、')}` : ''
  }
})

const coState = computed(() => {
  const v = coLevel.value
  if (v < 5) return { label: '优', tone: 'ok', hint: '空气清新' }
  if (v < 15) return { label: '良', tone: 'info', hint: '建议通风' }
  return { label: '差', tone: 'warn', hint: '请立即通风' }
})

const heart = computed(() => {
  if (!online.value) return mockHeartRate
  const bpm = Math.round(num(liveData.value.heart_rate_bpm, 0))
  const samples = history.heart.filter((v) => v > 0)
  const avg = samples.length ? Math.round(samples.reduce((a, b) => a + b, 0) / samples.length) : bpm
  return {
    bpm,
    resting: bpm,
    avg,
    min: samples.length ? Math.round(Math.min(...samples)) : bpm,
    max: samples.length ? Math.round(Math.max(...samples)) : bpm,
    status: bpm < 50 || bpm > 110 ? '异常' : bpm < 60 || bpm > 100 ? '留意' : '正常'
  }
})

const presence = computed(() => {
  if (!online.value) return mockPresence
  const p = liveData.value.presence || {}
  return {
    detected: Boolean(p.detected),
    distance: num(p.distance_m, 0),
    zone: p.zone || '客厅',
    duration: p.duration_s ? formatDuration(p.duration_s) : '刚刚',
    moving: Boolean(p.moving),
    sensor: '毫米波雷达 + PIR · 实时'
  }
})

const sensorList = computed(() => {
  if (!online.value) return mockSensorList
  return [
    {
      id: 'temp',
      name: '温度',
      value: fmt(temperature.value, 1),
      unit: '°C',
      icon: 'thermometer',
      tone: 'brand',
      trend: trendOf(history.temp),
      hint: '舒适区间 20–26°C',
      percent: clampPct(((temperature.value - 10) / 25) * 100)
    },
    {
      id: 'hum',
      name: '湿度',
      value: fmt(humidity.value, 0),
      unit: '%',
      icon: 'droplet',
      tone: 'info',
      trend: trendOf(history.hum, 0),
      hint: '舒适区间 40–60%',
      percent: clampPct(humidity.value)
    },
    {
      id: 'air',
      name: '空气质量',
      value: fmt(coLevel.value, 2),
      unit: 'ppm',
      icon: 'leaf',
      tone: coState.value.tone,
      trend: coState.value.label,
      hint: `CO · ${coState.value.hint}`,
      percent: clampPct((coLevel.value / 30) * 100)
    }
  ]
})

const tiles = computed(() => {
  if (!online.value) return mockSensorList.filter((s) => s.id !== 'temp')
  return [
    {
      id: 'hum',
      name: '湿度',
      value: fmt(humidity.value, 0),
      unit: '%',
      icon: 'droplet',
      tone: 'info',
      trend: trendOf(history.hum, 0),
      hint: '舒适区间 40–60%',
      percent: clampPct(humidity.value)
    },
    {
      id: 'water',
      name: '水箱',
      value: fmt(waterLiters.value, 1),
      unit: 'L',
      icon: 'droplet',
      tone: waterPct.value >= 40 ? 'ok' : 'warn',
      trend: `${fmt(waterPct.value, 0)}%`,
      hint: waterPct.value >= 40 ? '水量充足' : '建议及时补水',
      percent: clampPct(waterPct.value)
    }
  ]
})

/* —— 实时曲线：最近 30 个采样点，坐标轴标签稀疏显示 —— */
function sparseLabels(labels) {
  const total = labels.length
  if (!total) return []
  const step = Math.max(1, Math.ceil(total / 5))
  return labels.map((label, i) => (i % step === 0 || i === total - 1 ? label : ''))
}

function seriesOf(values, options) {
  const vals = values.slice(-30)
  return {
    values: vals,
    labels: sparseLabels(history.labels.slice(-vals.length)),
    min: options.min,
    max: options.max,
    ticks: options.ticks,
    unit: options.unit
  }
}

const sensorSeries = computed(() => {
  if (!online.value || history.temp.length < 2) return mockSeries
  // CO 在烹饪时会短时抬升到 6~7 ppm，纵轴上限按当前数据动态扩展，避免曲线画出绘图区
  const coPeak = Math.max(4, ...history.co)
  const coMax = Math.ceil(coPeak / 2) * 2
  return {
    temp: seriesOf(history.temp, { min: 15, max: 32, ticks: 4, unit: '°C' }),
    hum: seriesOf(history.hum, { min: 20, max: 80, ticks: 3, unit: '%' }),
    air: seriesOf(history.co, { min: 0, max: coMax, ticks: 4, unit: 'ppm' })
  }
})

const comfort = computed(() => (online.value ? Math.round(num(liveData.value.comfort, 0)) : 86))
const comfortTitle = computed(() => {
  if (!online.value) return '环境处于舒适区间'
  if (comfort.value >= 80) return '环境处于舒适区间'
  if (comfort.value >= 60) return '环境轻微偏离舒适区'
  return '建议尽快改善室内环境'
})
const comfortHint = computed(() =>
  online.value
    ? `${fmt(temperature.value, 1)}°C · ${fmt(humidity.value, 0)}% · CO ${fmt(coLevel.value, 2)} ppm`
    : '温度、湿度与空气质量均达标'
)
const comfortBadge = computed(() => {
  if (!online.value || comfort.value >= 80) return { text: '适宜久待', tone: 'emerald' }
  if (comfort.value >= 60) return { text: '可短时停留', tone: 'amber' }
  return { text: '建议通风', tone: 'rose' }
})

const tempDetail = computed(() =>
  online.value
    ? `湿度 ${fmt(humidity.value, 0)}% · CO ${fmt(coLevel.value, 2)} ppm`
    : '体感 24.1°C · 今日波动 ±1.8°C'
)
const tempMarkerStyle = computed(() => ({
  left: `${clampPct(((temperature.value - 18) / 8) * 100)}%`
}))

const distanceText = computed(() =>
  presence.value.detected ? `约 ${Math.max(1, Math.round(presence.value.distance))} m` : '—'
)
const heartBadge = computed(() =>
  heart.value.status === '正常'
    ? 'bg-emerald-50 text-emerald-600'
    : heart.value.status === '留意'
      ? 'bg-amber-50 text-amber-600'
      : 'bg-rose-50 text-rose-600'
)

/* —— 传感器 ↔ Tmart Home 曲线联动 —— */
const tmartCard = ref(null)
const activeId = ref('temp')
const activeSensor = computed(
  () => sensorList.value.find((s) => s.id === activeId.value) || sensorList.value[0]
)
const activeSeries = computed(() => sensorSeries.value[activeId.value] || sensorSeries.value.temp)

const SENSOR_THEME = {
  temp: {
    cardTone: 'amber',
    tile: 'border-amber-200/70 bg-gradient-to-br from-amber-50/90 via-orange-50/50 to-white hover:border-amber-300/80',
    active: 'ring-2 ring-amber-300/70 ring-offset-1 ring-offset-white',
    icon: 'bg-amber-100/80 text-amber-600',
    bar: 'bg-gradient-to-r from-amber-300 to-orange-500',
    dot: 'bg-amber-400',
    chart: { from: '#fcd34d', via: '#f59e0b', to: '#d97706' }
  },
  hum: {
    cardTone: 'sky',
    tile: 'border-sky-200/70 bg-gradient-to-br from-sky-50/90 via-cyan-50/50 to-white hover:border-sky-300/80',
    active: 'ring-2 ring-sky-300/70 ring-offset-1 ring-offset-white',
    icon: 'bg-sky-100/80 text-sky-600',
    bar: 'bg-gradient-to-r from-sky-300 to-sky-500',
    dot: 'bg-sky-400',
    chart: { from: '#7dd3fc', via: '#0ea5e9', to: '#0284c7' }
  },
  air: {
    cardTone: 'mint',
    tile: 'border-emerald-200/70 bg-gradient-to-br from-emerald-50/90 via-teal-50/50 to-white hover:border-emerald-300/80',
    active: 'ring-2 ring-emerald-300/70 ring-offset-1 ring-offset-white',
    icon: 'bg-emerald-100/80 text-emerald-600',
    bar: 'bg-gradient-to-r from-emerald-300 to-emerald-500',
    dot: 'bg-emerald-400',
    chart: { from: '#6ee7b7', via: '#10b981', to: '#059669' }
  }
}

const themeOf = (id) => SENSOR_THEME[id] || SENSOR_THEME.temp

function selectSensor(id) {
  activeId.value = id
  // 小屏时左栏在视口外，切换后滚回曲线卡片，保证能看到反馈
  if (window.matchMedia?.('(max-width: 1100px)')?.matches) {
    tmartCard.value?.$el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }
}

const barTone = {
  brand: 'bg-gradient-to-r from-sky-400 to-sky-500',
  info: 'bg-gradient-to-r from-sky-300 to-sky-400',
  ok: 'bg-gradient-to-r from-emerald-300 to-emerald-500',
  warn: 'bg-gradient-to-r from-amber-300 to-amber-500',
  muted: 'bg-gradient-to-r from-slate-300 to-slate-400'
}

/* —— 卡片点击：整卡等比放大（X/Y 同一比例），所在列同步加宽，其余列让位 —— */
const expanded = ref(null)
const expandedEl = ref(null)
const pageRoot = ref(null)
const isSmall = () => window.matchMedia?.('(max-width: 1100px)')?.matches

const expandClass = computed(() => {
  if (expanded.value === 'left') return 'expand-left'
  if (expanded.value === 'center') return 'expand-center'
  if (expanded.value === 'sensor' || expanded.value === 'alert') return 'expand-right'
  return ''
})

function collapseExpand() {
  const el = expandedEl.value
  if (el) {
    el.classList.remove('is-expanded')
    el.style.width = ''
    el.style.transform = ''
    el.style.transformOrigin = ''
    el.style.marginBottom = ''
  }
  if (pageRoot.value) pageRoot.value.style.gridTemplateColumns = ''
  expandedEl.value = null
  expanded.value = null
}

async function onCardClick(event, key) {
  // 卡片内部的按钮 / 链接保留原有交互，不触发放大
  if (event.target.closest('button, a, input, textarea, select, [data-no-focus]')) return
  if (isSmall()) return
  // currentTarget 在 await 之后会失效，先保存
  const el = event.currentTarget
  if (expanded.value === key) {
    collapseExpand()
    return
  }
  collapseExpand()
  // 先让布局回到未放大状态，再测量原始尺寸，避免切换卡片时比例算错
  await nextTick()

  const root = pageRoot.value
  const cols = [...root.querySelectorAll(':scope > .col-stack')]
  const index = key === 'left' ? 0 : key === 'center' ? 1 : 2
  const widths = cols.map((c) => c.getBoundingClientRect().width)

  const rect = el.getBoundingClientRect()
  const w0 = rect.width
  el.style.width = `${w0}px`
  const h0 = el.offsetHeight

  // 卡片自身还能占用的高度：列底减去卡片顶部（留 12px 余量）
  const colBottom = el.parentElement.getBoundingClientRect().bottom
  const available = Math.max(240, Math.min(window.innerHeight - 180, colBottom - rect.top - 12))

  // 等比缩放：宽度目标 ≥ 视口 1/3，同时不超过列的可视高度，保证整卡可见
  const widthScale = (window.innerWidth / 3 + 16) / w0
  const heightScale = available / h0
  const scale = Math.min(Math.max(widthScale, 1.12), heightScale)
  const visualWidth = w0 * scale

  // 放大列按卡片实际视觉宽度，剩余空间按原比例分给另外两列
  const total = widths.reduce((a, b) => a + b, 0)
  const rest = Math.max(0, total - visualWidth)
  const others = [0, 1, 2].filter((i) => i !== index)
  const otherSum = widths[others[0]] + widths[others[1]]
  const next = [...widths]
  next[index] = visualWidth
  next[others[0]] = (rest * widths[others[0]]) / otherSum
  next[others[1]] = (rest * widths[others[1]]) / otherSum
  root.style.gridTemplateColumns = next.map((w) => `${w}px`).join(' ')

  expanded.value = key
  el.style.transformOrigin = 'top left'
  el.style.transform = `scale(${scale})`
  el.style.marginBottom = `${Math.max(0, (scale - 1) * h0)}px`
  el.classList.add('is-expanded')
  expandedEl.value = el
}

function onKeydown(event) {
  if (event.key === 'Escape') {
    collapseExpand()
    innerTile.value = null
    innerSensor.value = null
  }
}

/* —— 组件内部的模块放大：放大自己、挤压同组其他模块 —— */
const innerTile = ref(null)
const innerSensor = ref(null)

function toggleInnerTile(index) {
  if (window.matchMedia?.('(max-width: 1100px)')?.matches) return
  innerTile.value = innerTile.value === index ? null : index
}

function toggleInnerSensor(index) {
  if (window.matchMedia?.('(max-width: 1100px)')?.matches) return
  innerSensor.value = innerSensor.value === index ? null : index
}

/* 4 个数据块按 2×2 排布：点击的块所在行/列权重变大，另一侧被压缩 */
const tileGridStyle = computed(() => {
  const i = innerTile.value
  const col =
    i === 0 || i === 2 ? '1.42fr 1fr' : i === 1 || i === 3 ? '1fr 1.42fr' : '1fr 1fr'
  const row =
    i === 0 || i === 1 ? '1.42fr 1fr' : i === 2 || i === 3 ? '1fr 1.42fr' : '1fr 1fr'
  return { gridTemplateColumns: col, gridTemplateRows: row }
})

const innerTileClass = (index) => ({
  'is-inner-expanded': innerTile.value === index,
  'is-inner-squeezed': innerTile.value !== null && innerTile.value !== index
})

/* 3 条传感器为纵向排列：点击的那条变高，其余被压扁 */
const sensorGridStyle = computed(() => {
  const i = innerSensor.value
  const rows =
    i === 0 ? '1.55fr 1fr 1fr' : i === 1 ? '1fr 1.55fr 1fr' : i === 2 ? '1fr 1fr 1.55fr' : '1fr 1fr 1fr'
  return { gridTemplateRows: rows }
})

const innerSensorClass = (index) => ({
  'is-inner-expanded': innerSensor.value === index,
  'is-inner-squeezed': innerSensor.value !== null && innerSensor.value !== index
})

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div ref="pageRoot" class="page-grid sensor-page" :class="expandClass">    <!-- 左：趋势与舒适度 -->
    <div class="col-stack">
      <PanelCard
        ref="tmartCard"
        class="scroll-mt-20 expandable-card"
        :class="{ 'is-expanded': expanded === 'left' }"
        title="Tmart Home"
        :subtitle="`客厅 · ${activeSensor.name}趋势`"
        icon="activity"
        :tone="themeOf(activeId).cardTone"
        @click="onCardClick($event, 'left')"
      >
        <template #actions>
          <span class="num text-base text-slate-900">
            {{ activeSensor.value }}<span class="ml-0.5 text-[11px] font-semibold text-slate-400">{{ activeSensor.unit }}</span>
          </span>
        </template>

        <div class="pt-1">
          <LineChart
            :values="activeSeries.values"
            :labels="activeSeries.labels"
            :min="activeSeries.min"
            :max="activeSeries.max"
            :ticks="activeSeries.ticks"
            :unit="activeSeries.unit"
            :tooltip-suffix="online ? '' : ':00'"
            :palette="themeOf(activeId).chart"
            :height="220"
          />
          <p class="mt-1 text-center text-[11px] text-slate-400">
            室内{{ activeSensor.name }} · {{ online ? '实时 · 最近 30 秒' : '最近 12 小时' }}
          </p>
          <p class="mt-0.5 text-center text-[10.5px] text-slate-400">
            点击右侧传感器可切换曲线
          </p>
        </div>

        <div class="my-4 border-t border-slate-100"></div>

        <div class="flex flex-col items-center gap-3 pb-1">
          <GaugeRing :value="comfort" :size="176" :thickness="11" pre="舒适度" label="环境评分" tone="brand" />
          <div class="text-center">
            <p class="text-[13px] font-medium text-slate-700">{{ comfortTitle }}</p>
            <p class="mt-0.5 text-[11px] text-slate-400">{{ comfortHint }}</p>
            <span
              class="mt-2 inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-semibold"
              :class="
                comfortBadge.tone === 'emerald'
                  ? 'bg-emerald-50 text-emerald-600'
                  : comfortBadge.tone === 'amber'
                    ? 'bg-amber-50 text-amber-600'
                    : 'bg-rose-50 text-rose-600'
              "
            >
              <span
                class="h-1.5 w-1.5 rounded-full"
                :class="
                  comfortBadge.tone === 'emerald'
                    ? 'bg-emerald-500'
                    : comfortBadge.tone === 'amber'
                      ? 'bg-amber-500'
                      : 'bg-rose-500'
                "
              ></span>
              {{ comfortBadge.text }}
            </span>
          </div>
        </div>
      </PanelCard>
    </div>

    <!-- 中：环境与体征 -->
    <div class="col-stack">
      <PanelCard
        class="expandable-card"
        :class="{ 'is-expanded': expanded === 'center' }"
        title="环境与体征"
        :subtitle="online ? '实时 · 1 Hz 推送' : '未连接 · 等待数据'"
        icon="thermometer"
        tone="blue"
        body-class="p-6"
        @click="onCardClick($event, 'center')"
      >
        <template #actions>
          <span
            class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-semibold"
            :class="online ? 'bg-emerald-50 text-emerald-600' : 'bg-slate-100 text-slate-500'"
          >
            <span
              class="h-1.5 w-1.5 rounded-full"
              :class="online ? 'bg-emerald-500 animate-pulse' : 'bg-slate-400'"
            ></span>
            {{ online ? '实时' : '离线' }}
          </span>
        </template>

        <div class="grid grid-cols-[minmax(180px,0.8fr)_minmax(0,1.3fr)] items-center gap-6">
          <div>
            <span class="text-[11px] font-medium uppercase tracking-[0.12em] text-slate-400">客厅温度</span>
            <div class="mt-1 flex items-baseline gap-1">
              <span class="num text-[56px] leading-none text-slate-900">{{ fmt(temperature, 1) }}</span>
              <span class="text-xl font-semibold text-slate-400">°C</span>
            </div>
            <p class="mt-2 text-[11.5px] text-slate-400">{{ tempDetail }}</p>

            <div class="mt-3 max-w-[240px]">
              <div class="relative h-1.5 w-full rounded-full bg-gradient-to-r from-sky-100 via-emerald-50 to-amber-100">
                <span class="absolute inset-y-0 left-[22%] right-[26%] rounded-full bg-emerald-400/25"></span>
                <span
                  class="absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-sky-500 bg-white shadow-sm transition-all duration-500"
                  :style="tempMarkerStyle"
                ></span>
              </div>
              <div class="mt-1.5 flex justify-between font-mono text-[10px] text-slate-400">
                <span>18°C</span>
                <span>26°C</span>
              </div>
            </div>
          </div>

          <div class="min-w-0">
            <LineChart
              :values="sensorSeries.temp.values"
              :labels="sensorSeries.temp.labels"
              :min="sensorSeries.temp.min"
              :max="sensorSeries.temp.max"
              :ticks="sensorSeries.temp.ticks"
              unit="°C"
              :tooltip-suffix="online ? '' : ':00'"
              :palette="SENSOR_THEME.temp.chart"
              :height="180"
            />
          </div>
        </div>

        <div class="tile-grid mt-4 grid grid-cols-2 gap-3" :style="tileGridStyle">
          <article
            v-for="(tile, index) in tiles"
            :key="tile.id"
            class="cursor-pointer overflow-hidden rounded-xl border border-slate-100 bg-slate-50/60 p-3.5 transition-all duration-200 hover:border-slate-200 hover:bg-white"
            :class="innerTileClass(index)"
            @click.stop="toggleInnerTile(index)"
          >
            <div class="flex items-center gap-2">
              <span
                class="grid h-6 w-6 place-items-center rounded-lg"
                :class="
                  tile.tone === 'ok'
                    ? 'bg-emerald-50 text-emerald-600'
                    : tile.tone === 'warn'
                      ? 'bg-amber-50 text-amber-600'
                      : 'bg-sky-50 text-sky-600'
                "
              >
                <AppIcon :name="tile.icon" :size="14" />
              </span>
              <span class="text-[12px] font-medium text-slate-500">{{ tile.name }}</span>
              <span class="ml-auto font-mono text-[10.5px] text-slate-400">{{ tile.trend }}</span>
            </div>
            <div class="mt-2">
              <p class="num text-2xl leading-none text-slate-900">
                {{ tile.value }}<span class="ml-1 text-[11px] font-semibold text-slate-400">{{ tile.unit }}</span>
              </p>
              <p class="tile-hint mt-1 text-[10.5px] text-slate-400">{{ tile.hint }}</p>
            </div>
            <div class="mt-2.5 h-1.5 overflow-hidden rounded-full bg-slate-200/70">
              <span
                class="block h-full rounded-full"
                :class="barTone[tile.tone] || barTone.brand"
                :style="{ width: `${tile.percent}%` }"
              ></span>
            </div>
          </article>

          <section
            class="cursor-pointer overflow-hidden rounded-xl border border-slate-100 p-3.5 transition-all duration-200"
            :class="innerTileClass(2)"
            @click.stop="toggleInnerTile(2)"
          >
            <div class="flex items-center gap-2">
              <span class="grid h-6 w-6 place-items-center rounded-lg bg-rose-50 text-rose-500">
                <AppIcon name="heart" :size="14" />
              </span>
              <span class="text-[12px] font-medium text-slate-500">心率</span>
              <span
                class="ml-auto inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold"
                :class="heartBadge"
              >
                <span class="h-1 w-1 rounded-full bg-current"></span>{{ heart.status }}
              </span>
            </div>
            <div class="mt-2 flex items-baseline gap-1">
              <span class="num text-[28px] leading-none text-slate-900">{{ heart.bpm }}</span>
              <span class="text-[10px] font-semibold uppercase tracking-wider text-slate-400">BPM</span>
            </div>
            <p class="tile-extra mt-1.5 text-[10.5px] text-slate-400">
              静息 {{ heart.resting }} · 今日均 {{ heart.avg }} · 区间 {{ heart.min }}–{{ heart.max }}
            </p>
            <p class="tile-extra mt-1 text-[9.5px] text-slate-300">参考值，不用于医疗诊断</p>
          </section>

          <section
            class="flex cursor-pointer items-center gap-3 overflow-hidden rounded-xl border border-slate-100 p-3.5 transition-all duration-200"
            :class="innerTileClass(3)"
            @click.stop="toggleInnerTile(3)"
          >
            <PresenceRadar
              :detected="presence.detected"
              :distance="presence.distance"
              :size="innerTile === 3 ? 88 : innerTile !== null ? 56 : 72"
              :show-caption="false"
            />
            <div class="min-w-0">
              <div class="flex items-center gap-2">
                <span class="text-[12px] font-medium text-slate-500">人体存在</span>
                <span
                  class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold"
                  :class="
                    presence.detected
                      ? 'bg-emerald-50 text-emerald-600'
                      : 'bg-slate-100 text-slate-500'
                  "
                >
                  <span
                    class="h-1 w-1 rounded-full"
                    :class="presence.detected ? 'bg-emerald-500' : 'bg-slate-400'"
                  ></span>{{ presence.detected ? '有人' : '无人' }}
                </span>
              </div>
              <p class="mt-1.5 text-[15px] font-semibold tracking-tight text-slate-900">
                {{ presence.detected ? '有人停留' : '当前无人' }}
                <span class="ml-1 font-mono text-xs font-semibold text-sky-600">{{ distanceText }}</span>
              </p>
              <p class="mt-1 truncate text-[10.5px] text-slate-400">
                {{ presence.zone }} · 停留 {{ presence.duration }}
              </p>
            </div>
          </section>
        </div>
      </PanelCard>
    </div>

    <!-- 右：传感器数据条 + 告警 -->
    <div class="col-stack">
      <PanelCard
        class="expandable-card"
        :class="{ 'is-expanded': expanded === 'sensor' }"
        title="传感器"
        :subtitle="online ? '3 个传感器 · 1 Hz 实时' : '3 个环境传感器在线'"
        icon="thermometer"
        tone="sky"
        @click="onCardClick($event, 'sensor')"
      >
        <div class="mb-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[10.5px] text-slate-400">
          <span
            class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-semibold"
            :class="liveSource.real ? 'bg-emerald-50 text-emerald-600' : 'bg-amber-50 text-amber-600'"
          >
            <span
              class="h-1 w-1 rounded-full"
              :class="liveSource.real ? 'bg-emerald-500' : 'bg-amber-400'"
            ></span>{{ liveSource.label }}
          </span>
          <span v-if="liveSource.missingText" class="truncate text-slate-300">{{ liveSource.missingText }}</span>
        </div>
        <div class="sensor-grid grid gap-2.5" :style="sensorGridStyle">
          <button
            v-for="(sensor, index) in sensorList"
            :key="sensor.id"
            type="button"
            class="group relative w-full overflow-hidden rounded-xl border p-3 text-left transition-all duration-200 hover:z-10 hover:scale-[1.03] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-300/70"
            :class="[
              themeOf(sensor.id).tile,
              activeId === sensor.id ? themeOf(sensor.id).active : '',
              innerSensorClass(index)
            ]"
            :aria-pressed="activeId === sensor.id"
            :aria-label="`查看${sensor.name}趋势`"
            @click.stop="selectSensor(sensor.id); toggleInnerSensor(index)"
          >
            <div class="flex items-start justify-between gap-2">
              <div class="flex items-center gap-2">
                <span
                  class="grid h-6 w-6 place-items-center rounded-lg transition-transform duration-200 group-hover:scale-110"
                  :class="themeOf(sensor.id).icon"
                >
                  <AppIcon :name="sensor.icon" :size="14" />
                </span>
                <span class="text-[12px] font-medium text-slate-600">{{ sensor.name }}</span>
                <span
                  v-if="activeId === sensor.id"
                  class="h-1.5 w-1.5 rounded-full"
                  :class="themeOf(sensor.id).dot"
                  aria-hidden="true"
                ></span>
              </div>
              <span class="num text-lg leading-none text-slate-900">
                {{ sensor.value }}<span class="ml-0.5 text-[10px] font-semibold text-slate-400">{{ sensor.unit }}</span>
              </span>
            </div>

            <div class="mt-2.5 h-1.5 overflow-hidden rounded-full bg-white/70">
              <span
                class="block h-full rounded-full transition-all duration-500"
                :class="themeOf(sensor.id).bar"
                :style="{ width: `${sensor.percent}%` }"
              ></span>
            </div>
            <p class="sensor-hint mt-1.5 text-[10.5px] text-slate-500/90">{{ sensor.hint }}</p>
          </button>
        </div>
      </PanelCard>

      <PanelCard
        class="expandable-card"
        :class="{ 'is-expanded': expanded === 'alert' }"
        title="告警记录"
        subtitle="今天 4 条"
        icon="bell"
        tone="rose"
        @click="onCardClick($event, 'alert')"
      >
        <AlertList :items="sensorAlerts" dense />
      </PanelCard>
    </div>
  </div>
</template>

<style scoped>
/* 列宽切换：点击的卡片所在列变宽，其他列自动让位 */
.sensor-page.expand-left {
  grid-template-columns: minmax(320px, 1.45fr) minmax(0, 1.55fr) minmax(280px, 0.9fr);
}

.sensor-page.expand-center {
  grid-template-columns: minmax(240px, 0.72fr) minmax(0, 2.6fr) minmax(280px, 0.8fr);
}

.sensor-page.expand-right {
  grid-template-columns: minmax(240px, 0.9fr) minmax(0, 1.55fr) minmax(320px, 1.45fr);
}

/* 卡片可点击放大；整卡按同一比例缩放，超出内容一律裁掉 */
.sensor-page :deep(.expandable-card) {
  cursor: zoom-in;
  overflow: hidden;
  transition: transform 0.28s ease, margin-bottom 0.28s ease, box-shadow 0.2s ease,
    border-color 0.2s ease;
}

.sensor-page :deep(.expandable-card.is-expanded) {
  cursor: zoom-out;
  border-color: rgb(186 230 253 / 0.9);
  box-shadow: 0 18px 44px -20px rgba(15, 23, 42, 0.3);
}

/* —— 组件内部模块：放大自己、挤压同组其他模块 —— */
.sensor-page :deep(.tile-grid) {
  height: 272px;
}

.sensor-page :deep(.sensor-grid) {
  height: 287px;
}

.sensor-page :deep(.tile-grid > *),
.sensor-page :deep(.sensor-grid > *) {
  min-height: 0;
  overflow: hidden;
  transition: box-shadow 0.2s ease, border-color 0.2s ease;
}

.sensor-page :deep(.is-inner-expanded) {
  border-color: rgb(186 230 253 / 0.9);
  box-shadow: 0 10px 28px -18px rgba(15, 23, 42, 0.35);
}

.sensor-page :deep(.is-inner-squeezed) {
  padding: 10px 12px;
}

.sensor-page :deep(.is-inner-squeezed) .tile-hint,
.sensor-page :deep(.is-inner-squeezed) .tile-extra,
.sensor-page :deep(.is-inner-squeezed) .sensor-hint {
  display: none;
}

@media (max-width: 1100px) {
  .sensor-page :deep(.is-expanded) .num {
    zoom: 1;
  }

  .sensor-page :deep(.tile-grid) {
    height: auto;
    grid-template-rows: none !important;
    grid-template-columns: 1fr 1fr;
  }

  .sensor-page :deep(.sensor-grid) {
    height: auto;
    grid-template-rows: none !important;
    grid-template-columns: 1fr;
  }
}
</style>
