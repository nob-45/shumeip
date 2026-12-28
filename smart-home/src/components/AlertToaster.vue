<script setup>
import { useRouter } from 'vue-router'
import AppIcon from './AppIcon.vue'
import { acknowledgeByElder, alertState, dismissToast, selectAlert } from '../alerts'

const router = useRouter()

function open(toast) {
  if (toast.alertId) selectAlert(toast.alertId)
  dismissToast(toast.id)
  router.push('/alerts')
}

function ack(toast) {
  if (toast.alertId) acknowledgeByElder(toast.alertId)
  dismissToast(toast.id)
}
</script>

<template>
  <TransitionGroup name="toast" tag="div" class="pointer-events-none fixed right-5 top-[76px] z-70 flex w-[366px] max-w-[calc(100vw-32px)] flex-col gap-2.5">
    <article
      v-for="toast in alertState.toasts"
      :key="toast.id"
      class="pointer-events-auto relative flex gap-3 rounded-2xl border border-slate-200/70 bg-white/95 p-3.5 shadow-[0_18px_40px_-16px_rgba(15,23,42,0.28)] backdrop-blur"
      :class="toast.kind === 'critical' ? 'ring-1 ring-rose-100' : toast.kind === 'info' ? 'ring-1 ring-sky-100' : 'ring-1 ring-amber-100'"
    >
      <span
        class="grid h-9 w-9 flex-none place-items-center rounded-xl"
        :class="toast.kind === 'critical' ? 'bg-rose-50 text-rose-500' : toast.kind === 'info' ? 'bg-sky-50 text-sky-600' : 'bg-amber-50 text-amber-500'"
      >
        <AppIcon :name="toast.icon || 'bell'" :size="18" />
      </span>

      <div class="min-w-0 flex-1">
        <div class="mb-1 flex items-center gap-2">
          <span
            class="rounded-md px-1.5 py-0.5 text-[10px] font-bold"
            :class="toast.target === 'elder' ? 'bg-emerald-50 text-emerald-600' : 'bg-slate-100 text-slate-500'"
          >
            {{ toast.target === 'elder' ? '老人端' : '监护人端' }}
          </span>
          <span class="font-mono text-[10px] tabular-nums text-slate-400">刚刚</span>
        </div>
        <p class="text-[13.5px] font-semibold tracking-tight text-slate-900">{{ toast.title }}</p>
        <p class="mt-0.5 text-[11.5px] leading-relaxed text-slate-500">{{ toast.text }}</p>
        <div class="mt-2 flex gap-2">
          <button
            v-if="toast.action === 'ack-elder'"
            class="rounded-lg bg-sky-500 px-3 py-1.5 text-[11.5px] font-semibold text-white transition hover:bg-sky-600"
            type="button"
            @click="ack(toast)"
          >
            我知道了
          </button>
          <button
            v-if="toast.alertId"
            class="rounded-lg bg-slate-100 px-3 py-1.5 text-[11.5px] font-semibold text-slate-600 transition hover:bg-slate-200"
            type="button"
            @click="open(toast)"
          >
            查看
          </button>
        </div>
      </div>

      <button
        class="absolute right-2.5 top-2.5 grid h-5 w-5 place-items-center rounded text-slate-300 transition hover:bg-slate-100 hover:text-slate-600"
        type="button"
        aria-label="关闭提醒"
        @click="dismissToast(toast.id)"
      >
        <AppIcon name="close" :size="13" />
      </button>
    </article>
  </TransitionGroup>
</template>

<style scoped>
.toast-enter-active,
.toast-leave-active {
  transition: opacity 0.2s ease, transform 0.2s ease;
}

.toast-enter-from,
.toast-leave-to {
  opacity: 0;
  transform: translateX(14px);
}

@media (max-width: 640px) {
  :deep(.toaster) {
    left: 12px;
    right: 12px;
    width: auto;
  }
}
</style>
