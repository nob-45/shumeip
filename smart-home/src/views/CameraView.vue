<script setup>
import { computed, onBeforeUnmount, reactive } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import PanelCard from '../components/PanelCard.vue'
import CameraFeed from '../components/CameraFeed.vue'
import AlertList from '../components/AlertList.vue'
import ToggleSwitch from '../components/ToggleSwitch.vue'
import { cameraEvents } from '../data/mock'
import { useLiveFeed } from '../composables/useLiveFeed'
import { useLocalCamera } from '../composables/useLocalCamera'

const enhance = reactive({ on: true })
const { state: live, setPrivacy } = useLiveFeed()
const { state: localCam, start: startLocalCam, stop: stopLocalCam } = useLocalCamera()

// 本机摄像头：画面和热力图都在浏览器里生成，完全不经过树莓派
const localActive = computed(() => localCam.active)

const onLocalToggle = (next) => {
  if (next) startLocalCam()
  else stopLocalCam()
}

onBeforeUnmount(() => {
  if (localCam.active) stopLocalCam()
})

// 帧内容标记：real_camera = 摄像头原始画面直通；heatmap_only = 本地渲染的热力图
const privacyMode = computed(() => live.privacy || live.frame?.privacy || 'heatmap_only')
const realVideo = computed(() => privacyMode.value === 'real_camera')
const videoLabel = computed(() => (realVideo.value ? '实时画面' : '热力图'))

// 服务端声明的可切换模式（只有直连摄像头时才会同时具备两种）
const modeOptions = computed(() => live.hello?.config?.video?.modes || [])
const canSwitch = computed(
  () => modeOptions.value.includes('real_camera') && modeOptions.value.includes('heatmap_only')
)

function pickMode(mode) {
  if (!canSwitch.value || localActive.value || mode === privacyMode.value) return
  setPrivacy(mode)
}

const status = computed(() => [
  {
    label: '连接状态',
    value: localActive.value
      ? '本机 · 本地渲染'
      : live.connected
        ? '在线 · 稳定'
        : live.status === 'reconnecting'
          ? '正在重连…'
          : live.status === 'connecting'
            ? '连接中…'
            : '离线'
  },
  {
    label: '推流帧率',
    value: localActive.value
      ? `${localCam.fps.toFixed(1)} fps · 本机热力图`
      : live.connected && live.fps
        ? `${live.fps.toFixed(1)} fps · ${videoLabel.value}`
        : '—'
  },
  {
    label: '端到端延迟',
    value: localActive.value
      ? '本机 · 无网络'
      : live.connected
        ? `${Math.round(live.latencyMs)} ms`
        : '—'
  },
  {
    label: '画面来源',
    value: localActive.value
      ? '本机摄像头 · 浏览器内热力图'
      : realVideo.value
        ? 'ESP32-CAM · 原始画面'
        : '树莓派渲染 · 热力图'
  }
])
</script>

<template>
  <div class="page-grid camera-page">
    <!-- 左：设备状态与隐私说明 -->
    <div class="col-stack">
      <PanelCard title="客厅摄像头" subtitle="客厅 · 主摄像头" icon="camera" tone="blue">
        <template #actions>
          <span
            class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-semibold"
            :class="live.connected ? 'bg-emerald-50 text-emerald-600' : 'bg-amber-50 text-amber-600'"
          >
            <span
              class="h-1.5 w-1.5 rounded-full"
              :class="live.connected ? 'bg-emerald-500' : 'bg-amber-400 animate-pulse'"
            ></span>
            {{ live.connected ? '在线' : '重连中' }}
          </span>
        </template>

        <ul>
          <li
            v-for="item in status"
            :key="item.label"
            class="flex items-center justify-between border-b border-slate-100 py-2.5 text-[12.5px] last:border-b-0"
          >
            <span class="text-slate-500">{{ item.label }}</span>
            <span class="font-medium text-slate-800">{{ item.value }}</span>
          </li>
        </ul>

        <div v-if="canSwitch" class="mt-3 border-t border-slate-100 pt-3">
          <div class="flex items-center justify-between">
            <span class="text-[12.5px] font-medium text-slate-700">画面模式</span>
            <div
              class="inline-flex rounded-xl bg-slate-100 p-0.5"
              :class="{ 'pointer-events-none opacity-40': localActive }"
            >
              <button
                v-for="opt in [
                  { value: 'real_camera', label: '实时画面' },
                  { value: 'heatmap_only', label: '热力图' }
                ]"
                :key="opt.value"
                type="button"
                class="rounded-[10px] px-2.5 py-1 text-[11.5px] font-semibold transition-colors duration-150"
                :class="
                  privacyMode === opt.value
                    ? 'bg-white text-slate-900 shadow-[0_1px_2px_rgba(15,23,42,0.12)]'
                    : 'text-slate-500 hover:text-slate-700'
                "
                :aria-pressed="privacyMode === opt.value"
                @click="pickMode(opt.value)"
              >
                {{ opt.label }}
              </button>
            </div>
          </div>
          <p class="mt-1.5 text-[11px] leading-relaxed text-slate-400">
            {{
              localActive
                ? '本机摄像头模式下，服务端的画面模式开关暂时不生效'
                : realVideo
                  ? '实时画面：直接看摄像头原始影像，仅在本机局域网内传输'
                  : '热力图：树莓派先脱敏再推送，原始画面不出设备'
            }}
          </p>
        </div>

        <div class="mt-3 border-t border-slate-100 pt-1">
          <ToggleSwitch
            :model-value="localActive"
            :disabled="localCam.starting"
            label="使用本机（电脑）摄像头"
            hint="浏览器直接采集，热力图在本机渲染，不经过树莓派"
            @update:model-value="onLocalToggle"
          />
          <p v-if="localCam.error" class="text-[11px] leading-relaxed text-rose-500">
            {{ localCam.error }}
          </p>
          <p v-else-if="localActive" class="text-[11px] leading-relaxed text-slate-400">
            当前画面来自{{ localCam.label || '本机摄像头' }}，在浏览器里直接转成热力图，不会上传。
          </p>
        </div>

        <div class="mt-3 border-t border-slate-100 pt-1">
          <ToggleSwitch v-model="enhance.on" label="智能增强" hint="夜视、清晰度自动调节" />
        </div>

        <p class="mt-2 text-[11px] leading-relaxed text-slate-400">
          画面由客厅的 ESP32-CAM 采集，经 USB 串口送入树莓派，再通过局域网推送到本页；不经过云端。
          摄像头暂时没接上时，可用上面的「使用本机（电脑）摄像头」先跑起来。
        </p>
      </PanelCard>

      <PanelCard title="隐私与存储" subtitle="默认保护" icon="shield" tone="teal">
        <ul class="flex flex-col gap-3">
          <li class="flex gap-2.5">
            <span
              class="grid h-7 w-7 flex-none place-items-center rounded-lg bg-teal-50 text-teal-600"
            >
              <AppIcon name="lock" :size="14" />
            </span>
            <div>
              <p class="text-[12.5px] font-medium text-slate-800">仅局域网内可见</p>
              <p class="mt-0.5 text-[11px] leading-relaxed text-slate-400">
                画面只在本地网络传输，不上传云端
              </p>
            </div>
          </li>
          <li class="flex gap-2.5">
            <span
              class="grid h-7 w-7 flex-none place-items-center rounded-lg bg-teal-50 text-teal-600"
            >
              <AppIcon name="user" :size="14" />
            </span>
            <div>
              <p class="text-[12.5px] font-medium text-slate-800">仅家人可查看</p>
              <p class="mt-0.5 text-[11px] leading-relaxed text-slate-400">查看需要授权，不向第三方共享</p>
            </div>
          </li>
          <li class="flex gap-2.5">
            <span
              class="grid h-7 w-7 flex-none place-items-center rounded-lg bg-teal-50 text-teal-600"
            >
              <AppIcon name="clock" :size="14" />
            </span>
            <div>
              <p class="text-[12.5px] font-medium text-slate-800">片段保留 7 天</p>
              <p class="mt-0.5 text-[11px] leading-relaxed text-slate-400">到期自动删除，可随时手动清除</p>
            </div>
          </li>
        </ul>
      </PanelCard>
    </div>

    <!-- 中：实时画面 -->
    <section class="relative min-h-0 overflow-hidden rounded-2xl shadow-[0_2px_12px_-4px_rgba(0,0,0,0.04)]">
      <CameraFeed live />
    </section>

    <!-- 右：事件记录 -->
    <div class="col-stack">
      <PanelCard title="事件记录" subtitle="今天 4 条动态" icon="bell" tone="violet">
        <AlertList :items="cameraEvents" />
      </PanelCard>
    </div>
  </div>
</template>

<style scoped>
.camera-page {
  align-items: stretch;
}
</style>
