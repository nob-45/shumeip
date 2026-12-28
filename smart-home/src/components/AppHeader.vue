<script setup>
import { useRoute } from 'vue-router'
import { computed, watch } from 'vue'
import { setConnected, useAppState } from '../store'
import { useLiveFeed } from '../composables/useLiveFeed'

const route = useRoute()
const state = useAppState()
const { state: live } = useLiveFeed()

// 把实时连接状态同步进全局 store，其它页面（聊天 / 告警）读到的都是真实状态
watch(
  () => live.connected,
  (value) => setConnected(value),
  { immediate: true }
)

const pageLabel = computed(() => route.meta?.label || '智护安康')
const pageSub = computed(() => route.meta?.subtitle || 'Home')

const linkLabel = computed(() => {
  if (live.connected) return live.fps ? `在线 · ${live.fps.toFixed(1)} fps` : '在线'
  if (live.status === 'reconnecting') return '重连中'
  if (live.status === 'connecting') return '连接中'
  return '离线'
})
const linkDot = computed(() => {
  if (live.connected) return 'bg-emerald-500'
  if (live.status === 'connecting' || live.status === 'reconnecting') return 'bg-amber-400 animate-pulse'
  return 'bg-slate-400'
})
</script>

<template>
  <!-- 悬浮顶栏：完全透明，只做极轻的背景模糊，文字靠投影保证可读 -->
  <header
    class="fixed inset-x-0 top-0 z-40 grid h-16 grid-cols-[1fr_auto_1fr] items-center gap-4 bg-transparent px-6 backdrop-blur-sm"
  >
    <router-link
      class="flex min-w-0 items-center gap-2.5 drop-shadow-sm"
      to="/camera"
      aria-label="智护安康"
    >
      <span class="grid h-8 w-8 place-items-center rounded-xl bg-sky-500 text-white shadow-sm">
        <svg viewBox="0 0 32 32" width="18" height="18" aria-hidden="true">
          <path
            d="M5 27V14.5L16 5l11 9.5V27a2 2 0 0 1-2 2h-6v-7.4h-6V29H7a2 2 0 0 1-2-2z"
            fill="currentColor"
          />
        </svg>
      </span>
      <span class="whitespace-nowrap text-[17px] font-semibold tracking-tight text-slate-800">
        智护安康
      </span>
    </router-link>

    <div class="text-center leading-tight drop-shadow-sm">
      <h1 class="text-[15px] font-semibold tracking-tight text-slate-800">{{ pageLabel }}</h1>
      <p class="mt-0.5 inline-flex items-center gap-1.5 text-[11px] font-medium text-slate-600">
        <span class="h-1.5 w-1.5 rounded-full" :class="linkDot"></span>
        {{ pageSub }} · {{ linkLabel }}
      </p>
    </div>

    <div class="flex items-center justify-end gap-2 drop-shadow-sm">
      <button
        type="button"
        title="个人中心"
        class="h-9 w-9 overflow-hidden rounded-full bg-transparent ring-2 ring-white/80 ring-offset-1 ring-offset-white/30 transition hover:ring-sky-300"
      >
        <img :src="state.user.avatar" :alt="state.user.name" class="h-full w-full object-cover" />
      </button>
    </div>
  </header>
</template>
