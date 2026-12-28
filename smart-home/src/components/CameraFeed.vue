<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import AppIcon from './AppIcon.vue'
import { useLiveFeed } from '../composables/useLiveFeed'
import { useLocalCamera } from '../composables/useLocalCamera'

const props = defineProps({
  src: { type: String, default: 'img/living-room.jpg' },
  live: { type: Boolean, default: true },
  detected: { type: Boolean, default: true }
})

const { state: feed, togglePause, reconnect } = useLiveFeed()
const { state: localCam } = useLocalCamera()

const stage = ref(null)
const clock = ref('')
let timer = null

function tick() {
  const now = new Date()
  const pad = (n) => String(n).padStart(2, '0')
  clock.value = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`
}

onMounted(() => {
  tick()
  timer = window.setInterval(tick, 1000)
})

onBeforeUnmount(() => window.clearInterval(timer))

/* —— 实时画面：本机摄像头优先，其次服务端推流，最后退回本地占位图 —— */
const localFrame = computed(() => (localCam.active ? localCam.frame : null))
const frame = computed(() => localFrame.value || feed.frame)
const displaySrc = computed(() => frame.value?.img || props.src)
const waitingFirstFrame = computed(
  () => props.live && feed.connected && !frame.value && !localCam.starting
)

// 帧内容标记：real_camera = 摄像头原始画面直通；heatmap_only = 渲染出的热力图
const realFrame = computed(() => !localFrame.value && (feed.privacy || frame.value?.privacy) === 'real_camera')
const videoLabel = computed(() => {
  if (localFrame.value) return '本机热力图'
  return realFrame.value ? '实时画面' : '热力图'
})

const badgeText = computed(() => {
  if (localFrame.value) return 'LOCAL'
  if (feed.connected) return 'LIVE'
  return feed.status === 'reconnecting' ? 'RETRY' : 'OFF'
})
const badgeDot = computed(() =>
  localFrame.value || feed.connected ? 'bg-emerald-400' : 'bg-amber-400'
)

const statusText = computed(() => {
  if (localCam.starting) return '正在打开摄像头…'
  if (localFrame.value) return '本机热力图'
  if (feed.paused) return '已暂停'
  if (feed.connected) {
    if (!frame.value) return '等待首帧…'
    return realFrame.value ? '实时画面' : '实时热力图'
  }
  if (feed.status === 'reconnecting') return '正在重连…'
  if (feed.status === 'connecting') return '连接中…'
  return '连接中断'
})
const statusDot = computed(() =>
  localFrame.value || feed.connected ? 'bg-emerald-400' : 'bg-amber-400'
)

const fpsText = computed(() =>
  localFrame.value ? `${localCam.fps.toFixed(1)} fps` : `${feed.fps.toFixed(1)} fps`
)
const latencyText = computed(() =>
  localFrame.value ? '本机' : `${Math.round(feed.latencyMs)} ms`
)

function downloadFrame() {
  const img = frame.value?.img
  if (!img) return
  const a = document.createElement('a')
  const stamp = new Date().toISOString().replace(/[:.]/g, '-')
  a.href = img
  a.download = `snapshot-${stamp}.jpg`
  document.body.appendChild(a)
  a.click()
  a.remove()
}

function toggleFullscreen() {
  const el = stage.value
  if (!el) return
  if (document.fullscreenElement) {
    document.exitFullscreen?.()
  } else {
    el.requestFullscreen?.()
  }
}
</script>

<template>
  <div ref="stage" class="group relative h-full w-full overflow-hidden rounded-2xl bg-slate-950">
    <img
      class="absolute inset-0 h-full w-full scale-[1.02]"
      :class="frame ? 'object-contain' : 'object-cover'"
      :src="displaySrc"
      alt="客厅实时画面"
      draggable="false"
    />

    <!-- 暗角 + 顶部/底部压暗，保证浮层可读 -->
    <div
      class="pointer-events-none absolute inset-0 bg-[radial-gradient(120%_90%_at_50%_45%,transparent_45%,rgba(2,6,23,0.55)_100%)]"
    ></div>
    <div
      class="pointer-events-none absolute inset-x-0 top-0 h-28 bg-gradient-to-b from-slate-950/50 to-transparent"
    ></div>
    <div
      class="pointer-events-none absolute inset-x-0 bottom-0 h-40 bg-gradient-to-t from-slate-950/70 to-transparent"
    ></div>

    <!-- 扫描线 -->
    <div class="scanline pointer-events-none absolute inset-0"></div>

    <!-- 无帧 / 暂停提示 -->
    <div
      v-if="waitingFirstFrame || feed.paused"
      class="pointer-events-none absolute inset-0 z-10 grid place-items-center bg-slate-950/45 backdrop-blur-[1px]"
    >
      <div class="rounded-xl border border-white/10 bg-black/45 px-4 py-3 text-center text-white backdrop-blur-md">
        <p class="text-[13px] font-semibold">
          {{ feed.paused ? '画面已暂停' : statusText }}
        </p>
        <p class="mt-1 text-[10.5px] text-white/60">
          {{ feed.paused ? '树莓派已暂停推流，点击右下角继续' : '树莓派正在等待摄像头首帧' }}
        </p>
      </div>
    </div>

    <!-- 取景框四角 -->
    <span class="corner corner-tl"></span>
    <span class="corner corner-tr"></span>
    <span class="corner corner-bl"></span>
    <span class="corner corner-br"></span>

    <!-- 顶部状态 -->
    <div class="absolute inset-x-5 top-5 flex items-start justify-between gap-3">
      <div
        class="inline-flex items-center gap-2 rounded-lg border border-white/10 bg-black/40 px-2.5 py-1.5 text-[11px] font-semibold text-white backdrop-blur-md"
      >
        <span
          class="h-1.5 w-1.5 rounded-full"
          :class="[badgeDot, feed.connected ? 'live-dot' : '']"
        ></span>
        <span class="tracking-widest">{{ badgeText }}</span>
        <span class="h-3 w-px bg-white/20"></span>
        <span class="font-medium tracking-wide text-white/75">{{ videoLabel }}</span>
      </div>

      <div class="flex flex-col items-end gap-2">
        <div
          class="inline-flex items-center gap-1.5 rounded-lg border border-emerald-300/20 bg-emerald-500/15 px-2.5 py-1.5 text-[11px] font-medium text-emerald-100 backdrop-blur-md"
        >
          <AppIcon name="shield" :size="13" />
          {{ realFrame ? 'ESP32-CAM · 局域网' : '原始画面不出设备' }}
        </div>
        <div
          class="inline-flex items-center gap-2 rounded-lg border border-white/10 bg-black/40 px-2.5 py-1 font-mono text-[10.5px] text-white/70 backdrop-blur-md"
        >
          <span>{{ fpsText }}</span>
          <span class="h-2.5 w-px bg-white/20"></span>
          <span>{{ latencyText }}</span>
          <span class="h-2.5 w-px bg-white/20"></span>
          <span>#{{ frame?.seq ?? '--' }}</span>
        </div>
      </div>
    </div>

    <!-- 人形检测框：无实时帧时显示在占位图上，实时画面不做任何定位标注 -->
    <div
      v-if="detected && live && !frame"
      class="detect-box absolute left-[44%] top-[56%] h-[24%] w-[27%] rounded-lg"
    >
      <span class="detect-label">检测到人形</span>
    </div>

    <!-- 悬浮工具 -->
    <div class="absolute bottom-[86px] right-5 flex gap-2 opacity-0 transition-opacity duration-200 focus-within:opacity-100 group-hover:opacity-100 md:opacity-100">
      <button
        type="button"
        title="保存当前画面"
        class="grid h-9 w-9 place-items-center rounded-xl border border-white/10 bg-black/40 text-white backdrop-blur-md transition hover:bg-sky-500/70 disabled:opacity-40"
        :disabled="!frame"
        @click.stop="downloadFrame"
      >
        <AppIcon name="download" :size="17" />
      </button>
      <button
        type="button"
        title="全屏"
        class="grid h-9 w-9 place-items-center rounded-xl border border-white/10 bg-black/40 text-white backdrop-blur-md transition hover:bg-sky-500/70"
        @click.stop="toggleFullscreen"
      >
        <AppIcon name="expand" :size="17" />
      </button>
    </div>

    <!-- 底部信息：毛玻璃 -->
    <div class="absolute inset-x-5 bottom-5 flex items-end justify-between gap-3">
      <div class="rounded-xl border border-white/10 bg-black/40 px-3.5 py-2.5 backdrop-blur-md">
        <div class="flex items-center gap-2 text-[11px] font-medium text-white/70">
          <span class="h-1.5 w-1.5 rounded-full" :class="statusDot"></span>
          <span class="font-mono tabular-nums text-white">{{ clock }}</span>
          <span class="h-1 w-1 rounded-full bg-white/30"></span>
          <span>{{ statusText }}</span>
        </div>
        <p class="mt-1 text-[17px] font-semibold tracking-tight text-white">Living Room</p>
        <p class="text-[11px] text-white/60">主摄像头 · 客厅 · {{ videoLabel }}</p>
      </div>

      <div class="flex items-center gap-2">
        <button
          v-if="!feed.connected"
          type="button"
          class="inline-flex h-9 items-center gap-1.5 rounded-xl border border-white/10 bg-black/40 px-3 text-xs font-medium text-white backdrop-blur-md transition hover:bg-amber-500/70"
          @click.stop="reconnect"
        >
          <AppIcon name="activity" :size="15" />
          重连
        </button>
        <button
          type="button"
          :title="feed.paused ? '继续画面' : '暂停画面'"
          class="inline-flex h-9 items-center gap-1.5 rounded-xl border border-white/10 bg-black/40 px-3 text-xs font-medium text-white backdrop-blur-md transition hover:bg-sky-500/70"
          @click.stop="togglePause"
        >
          <AppIcon :name="feed.paused ? 'play' : 'pause'" :size="15" />
          {{ feed.paused ? '继续' : '暂停' }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.scanline {
  background: linear-gradient(180deg, transparent 0%, rgba(148, 187, 255, 0.06) 45%, transparent 55%);
  background-size: 100% 220%;
  animation: scan 8s linear infinite;
  mix-blend-mode: screen;
}

@keyframes scan {
  0% {
    background-position: 0 -60%;
  }
  100% {
    background-position: 0 160%;
  }
}

.live-dot {
  box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.6);
  animation: live-pulse 2s ease-out infinite;
}

@keyframes live-pulse {
  0% {
    box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.55);
  }
  70% {
    box-shadow: 0 0 0 6px rgba(52, 211, 153, 0);
  }
  100% {
    box-shadow: 0 0 0 0 rgba(52, 211, 153, 0);
  }
}

.corner {
  position: absolute;
  width: 38px;
  height: 38px;
  border: 2px solid rgba(186, 213, 255, 0.85);
  border-radius: 6px;
  filter: drop-shadow(0 0 6px rgba(147, 197, 253, 0.4));
}

.corner-tl {
  top: 18px;
  left: 18px;
  border-right: 0;
  border-bottom: 0;
}

.corner-tr {
  top: 18px;
  right: 18px;
  border-left: 0;
  border-bottom: 0;
}

.corner-bl {
  bottom: 18px;
  left: 18px;
  border-right: 0;
  border-top: 0;
}

.corner-br {
  bottom: 18px;
  right: 18px;
  border-left: 0;
  border-top: 0;
}

.detect-box {
  border: 1.5px solid rgba(125, 175, 255, 0.55);
  box-shadow: inset 0 0 24px rgba(59, 130, 246, 0.12);
  animation: detect-breathe 4.5s ease-in-out infinite;
}

.detect-box::before,
.detect-box::after {
  content: '';
  position: absolute;
  width: 12px;
  height: 12px;
  border: 2px solid rgba(191, 219, 254, 0.9);
  border-radius: 3px;
}

.detect-box::before {
  top: -3px;
  left: -3px;
  border-right: 0;
  border-bottom: 0;
}

.detect-box::after {
  bottom: -3px;
  right: -3px;
  border-left: 0;
  border-top: 0;
}

.detect-label {
  position: absolute;
  left: -1px;
  top: -22px;
  padding: 2px 7px;
  border-radius: 5px;
  border: 1px solid rgba(147, 197, 253, 0.45);
  background: rgba(30, 64, 175, 0.6);
  color: #eff6ff;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.02em;
  white-space: nowrap;
  backdrop-filter: blur(6px);
}

@keyframes detect-breathe {
  0%,
  100% {
    opacity: 0.45;
  }
  50% {
    opacity: 0.95;
  }
}

@media (max-width: 820px) {
  .corner {
    width: 28px;
    height: 28px;
  }

  .detect-box {
    display: none;
  }
}
</style>
