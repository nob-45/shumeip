<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import PanelCard from '../components/PanelCard.vue'
import AlertList from '../components/AlertList.vue'
import { assistant, cameraEvents, chatOverview, chatSessions } from '../data/mock'
import { useAppState } from '../store'

const app = useAppState()

const sessions = ref(chatSessions.map((s) => ({ ...s })))
const activeId = ref(chatSessions[0].id)
const filter = ref('all')
const playingId = ref(null)
const threadEl = ref(null)
let playTimer = null

const activeSession = computed(
  () => sessions.value.find((s) => s.id === activeId.value) || sessions.value[0]
)

const filterList = computed(() => {
  const list = activeSession.value.messages
  return [
    { key: 'all', label: '全部', count: list.length },
    { key: 'text', label: '文字', count: list.filter((m) => m.kind !== 'voice').length },
    { key: 'voice', label: '语音', count: list.filter((m) => m.kind === 'voice').length }
  ]
})

const visibleMessages = computed(() => {
  const list = activeSession.value.messages
  if (filter.value === 'text') return list.filter((m) => m.kind !== 'voice')
  if (filter.value === 'voice') return list.filter((m) => m.kind === 'voice')
  return list
})

const voiceWave = [8, 14, 20, 12, 24, 18, 10, 22, 16, 9, 19, 13]

function selectSession(id) {
  activeId.value = id
  filter.value = 'all'
  playingId.value = null
  scrollToTop()
}

function togglePlay(id) {
  window.clearTimeout(playTimer)
  if (playingId.value === id) {
    playingId.value = null
    return
  }
  playingId.value = id
  playTimer = window.setTimeout(() => {
    playingId.value = null
  }, 2400)
}

function scrollToTop() {
  nextTick(() => {
    const el = threadEl.value
    if (el) el.scrollTop = 0
  })
}

watch([activeId, filter], scrollToTop)

onMounted(scrollToTop)
</script>

<template>
  <div class="page-grid chat-page">
    <!-- 左：助手信息与记录说明（吸附在视口，中间记录独立滚动） -->
    <div class="col-stack">
      <PanelCard title="康康" subtitle="家庭 AI 管家" icon="sparkles" tone="violet">
        <div class="flex items-center gap-3.5 pb-1">
          <div class="relative flex-none">
            <span class="absolute inset-0 animate-pulse rounded-2xl bg-sky-400/30 blur-lg"></span>
            <span class="absolute -inset-1 rounded-[18px] border border-sky-200/70"></span>
            <img
              class="relative h-14 w-14 rounded-2xl object-cover shadow-lg ring-2 ring-white"
              :src="assistant.avatar"
              :alt="assistant.name"
            />
            <span class="absolute -bottom-0.5 -right-0.5 h-3 w-3 rounded-full bg-emerald-400 ring-2 ring-white"></span>
          </div>
          <div class="min-w-0">
            <p class="text-[15px] font-semibold tracking-tight text-slate-900">你好，我是康康</p>
            <p class="mt-1 text-[11.5px] leading-relaxed text-slate-400">
              这里保存着你和我的历史对话记录，仅可查看。
            </p>
            <span class="mt-2 inline-flex items-center gap-1.5 rounded-full bg-emerald-50 px-2.5 py-0.5 text-[10.5px] font-semibold text-emerald-600">
              <span class="h-1 w-1 rounded-full bg-emerald-500"></span>在线
            </span>
          </div>
        </div>
      </PanelCard>

      <PanelCard title="记录说明" subtitle="本地保存" icon="lock" tone="gray">
        <dl class="text-[12px]">
          <div class="flex items-center justify-between border-b border-slate-100 py-2.5">
            <dt class="text-slate-500">保存位置</dt>
            <dd class="font-medium text-slate-800">本机 · 不上传</dd>
          </div>
          <div class="flex items-center justify-between border-b border-slate-100 py-2.5">
            <dt class="text-slate-500">保留时长</dt>
            <dd class="font-medium text-slate-800">{{ chatOverview.retention }}</dd>
          </div>
          <div class="flex items-center justify-between border-b border-slate-100 py-2.5">
            <dt class="text-slate-500">最近同步</dt>
            <dd class="font-mono tabular-nums text-slate-800">{{ chatOverview.savedAt }}</dd>
          </div>
          <div class="flex items-center justify-between py-2.5">
            <dt class="text-slate-500">最近一条</dt>
            <dd class="font-mono tabular-nums text-slate-800">{{ chatOverview.lastAt }}</dd>
          </div>
        </dl>
      </PanelCard>
    </div>

    <!-- 中：只读记录 -->
    <section class="surface flex min-h-0 transform-gpu flex-col overflow-hidden">
      <header class="flex flex-none items-center justify-between gap-3 border-b border-slate-100 px-5 py-4">
        <div class="flex items-center gap-3">
          <img class="h-10 w-10 rounded-xl" :src="assistant.avatar" :alt="assistant.name" />
          <div>
            <p class="text-[15px] font-semibold tracking-tight text-slate-900">{{ assistant.name }}</p>
            <p class="mt-0.5 inline-flex items-center gap-1.5 text-[11px] text-slate-400">
              <span class="h-1.5 w-1.5 rounded-full bg-emerald-500"></span>
              只读 · 历史记录
            </p>
          </div>
        </div>
        <div class="flex items-center gap-2">
          <span class="inline-flex items-center gap-1 rounded-full bg-slate-100 px-2.5 py-1 text-[10.5px] font-medium text-slate-500">
            <AppIcon name="lock" :size="12" />
            仅查看
          </span>
          <button
            class="grid h-8 w-8 place-items-center rounded-lg text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
            type="button"
            title="更多"
          >
            <AppIcon name="more" :size="18" />
          </button>
        </div>
      </header>

      <div class="flex flex-none flex-wrap items-center justify-between gap-3 border-b border-slate-100 bg-slate-50/50 px-5 py-3">
        <div class="min-w-0">
          <h2 class="truncate text-[13.5px] font-semibold text-slate-900">{{ activeSession.title }}</h2>
          <p class="mt-0.5 text-[11px] text-slate-400">
            {{ activeSession.date }} · {{ activeSession.time }} · {{ activeSession.messages.length }} 条记录
          </p>
        </div>
        <div class="flex flex-none items-center gap-1 rounded-full bg-slate-100/80 p-1">
          <button
            v-for="item in filterList"
            :key="item.key"
            class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-medium transition-all duration-200"
            :class="filter === item.key ? 'bg-white text-sky-600 shadow-sm' : 'text-slate-500 hover:text-slate-700'"
            type="button"
            @click="filter = item.key"
          >
            {{ item.label }}
            <span class="font-mono text-[10px] tabular-nums" :class="filter === item.key ? 'text-sky-500' : 'text-slate-400'">{{ item.count }}</span>
          </button>
        </div>
      </div>

      <div ref="threadEl" class="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto bg-slate-50/30 px-5 py-4">
        <div
          v-for="message in visibleMessages"
          :key="message.id"
          class="flex max-w-[82%] items-end gap-2.5"
          :class="message.from === 'user' ? 'flex-row-reverse self-end' : 'self-start'"
        >
          <img
            v-if="message.from === 'assistant'"
            class="mb-5 h-7 w-7 flex-none rounded-lg"
            :src="assistant.avatar"
            alt=""
          />
          <img v-else class="mb-5 h-7 w-7 flex-none rounded-lg" :src="app.user.avatar" alt="" />

          <div class="flex min-w-0 flex-col" :class="message.from === 'user' ? 'items-end' : 'items-start'">
            <div
              v-if="message.kind === 'voice'"
              class="group flex min-w-[210px] items-center gap-2.5 rounded-2xl rounded-br-md bg-gradient-to-r from-teal-500 to-teal-600 px-2.5 py-2 text-white shadow-md transition-colors duration-200 hover:from-sky-500 hover:to-sky-600"
            >
              <button
                class="grid h-7 w-7 flex-none place-items-center rounded-full bg-white/20 transition hover:bg-white/30"
                type="button"
                :aria-label="playingId === message.id ? '暂停播放' : '播放语音记录'"
                @click="togglePlay(message.id)"
              >
                <AppIcon :name="playingId === message.id ? 'pause' : 'play'" :size="12" />
              </button>
              <span class="flex h-6 flex-1 items-center gap-[2.5px]">
                <i
                  v-for="(bar, i) in voiceWave"
                  :key="i"
                  class="block w-[2.5px] rounded-full bg-white/80 transition-all duration-200 group-hover:bg-white"
                  :class="{ 'animate-pulse': playingId === message.id }"
                  :style="{ height: `${bar}px`, animationDelay: `${(i * 0.07).toFixed(2)}s` }"
                ></i>
              </span>
              <span class="font-mono text-[10.5px] font-semibold text-white/85">{{ message.duration }}</span>
            </div>

            <div
              v-else
              class="rounded-2xl px-3.5 py-2.5 text-[13.5px] leading-relaxed"
              :class="
                message.from === 'user'
                  ? 'rounded-br-md bg-sky-500 text-white shadow-md'
                  : 'rounded-bl-md border border-slate-100 bg-white text-slate-700 shadow-sm'
              "
            >
              <p class="whitespace-pre-wrap">{{ message.text }}</p>

              <div
                v-if="message.kind === 'card'"
                class="mt-2.5 flex items-center gap-2.5 rounded-xl border border-slate-100 bg-slate-50/70 p-2.5"
              >
                <span class="grid h-7 w-7 flex-none place-items-center rounded-lg bg-sky-50 text-sky-600">
                  <AppIcon :name="message.card.icon" :size="15" />
                </span>
                <div class="min-w-0 flex-1">
                  <p class="truncate text-[12px] font-semibold text-slate-800">{{ message.card.title }}</p>
                  <p class="truncate text-[10px] text-slate-400">{{ message.card.meta }}</p>
                </div>
                <router-link class="inline-flex flex-none items-center gap-0.5 text-[11px] font-semibold text-sky-600" to="/camera">
                  查看
                  <AppIcon name="chevron-right" :size="12" />
                </router-link>
              </div>

              <div v-if="message.kind === 'stat'" class="mt-2.5 grid grid-cols-3 gap-2 border-t border-slate-100 pt-2.5">
                <div v-for="stat in message.stats" :key="stat.label">
                  <p class="text-[10px] text-slate-400">{{ stat.label }}</p>
                  <p class="mt-0.5 font-mono text-[12px] font-bold tabular-nums text-slate-800">{{ stat.value }}</p>
                </div>
              </div>
            </div>

            <span class="mt-1 px-1 font-mono text-[10px] tabular-nums text-slate-400">{{ message.time }}</span>
          </div>
        </div>

        <p v-if="!visibleMessages.length" class="m-auto flex items-center gap-2 text-[12.5px] text-slate-400">
          <AppIcon name="search" :size="18" />
          当前筛选下没有记录
        </p>
      </div>

      <footer class="flex flex-none items-center justify-between gap-3 border-t border-slate-100 bg-white px-5 py-3 text-[11px] text-slate-400">
        <span class="inline-flex items-center gap-1.5">
          <AppIcon name="lock" :size="12" />
          历史记录只读，保存在本机，不会上传云端
        </span>
        <span class="font-mono tabular-nums">最近同步 {{ chatOverview.savedAt }}</span>
      </footer>
    </section>

    <!-- 右：会话列表与设备提醒 -->
    <div class="col-stack">
      <PanelCard title="会话记录" :subtitle="`共 ${sessions.length} 段对话`" icon="chat" tone="blue">
        <ul class="flex flex-col gap-1">
          <li v-for="session in sessions" :key="session.id">
            <button
              class="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left transition-all duration-200"
              :class="
                session.id === activeId
                  ? 'bg-sky-50/70 ring-1 ring-sky-100'
                  : 'hover:bg-slate-50'
              "
              type="button"
              @click="selectSession(session.id)"
            >
              <span
                class="grid h-7 w-7 flex-none place-items-center rounded-lg"
                :class="session.id === activeId ? 'bg-white text-sky-600 shadow-sm' : 'bg-slate-100 text-slate-500'"
              >
                <AppIcon name="chat" :size="14" />
              </span>
              <span class="flex min-w-0 flex-1 flex-col gap-0.5">
                <span class="truncate text-[12.5px] font-semibold text-slate-800">{{ session.title }}</span>
                <span class="truncate text-[10.5px] text-slate-400">
                  {{ session.date }} · {{ session.time }} · {{ session.messages.length }} 条
                </span>
              </span>
              <span
                v-if="session.messages.some((m) => m.kind === 'voice')"
                class="flex-none rounded-full bg-teal-50 px-1.5 py-0.5 text-[9.5px] font-bold text-teal-600"
              >
                语音
              </span>
            </button>
          </li>
        </ul>
      </PanelCard>

      <PanelCard title="设备提醒" subtitle="记录中的联动事件" icon="bell" tone="violet">
        <AlertList :items="cameraEvents.slice(0, 3)" dense />
        <router-link class="mt-2 inline-flex items-center gap-1 text-[12px] font-semibold text-sky-600" to="/camera">
          打开摄像头页面
          <AppIcon name="chevron-right" :size="13" />
        </router-link>
      </PanelCard>
    </div>
  </div>
</template>

<style scoped>
.chat-page {
  overflow: hidden;
}
</style>
