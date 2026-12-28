<script setup>
import AppIcon from './AppIcon.vue'

defineProps({
  items: { type: Array, required: true },
  dense: { type: Boolean, default: false }
})

const toneIcon = {
  danger: 'bg-rose-50 text-rose-500',
  info: 'bg-sky-50 text-sky-600',
  ok: 'bg-emerald-50 text-emerald-600',
  warn: 'bg-amber-50 text-amber-500',
  muted: 'bg-slate-100 text-slate-500'
}

const iconName = (item) => item.icon || (item.tone === 'danger' ? 'alert' : item.tone === 'ok' ? 'check' : 'info')
</script>

<template>
  <ul class="flex flex-col">
    <li
      v-for="item in items"
      :key="item.id"
      class="flex items-center gap-3 border-b border-slate-100 px-1 py-3 transition-all duration-200 last:border-b-0 hover:bg-slate-50"
      :class="dense ? 'rounded-lg py-2.5' : 'rounded-xl'"
    >
      <span
        class="grid h-7 w-7 flex-none place-items-center rounded-lg"
        :class="toneIcon[item.tone || 'info']"
      >
        <AppIcon :name="iconName(item)" :size="14" :stroke="1.9" />
      </span>

      <div class="min-w-0 flex-1">
        <p class="truncate text-[13px] font-semibold text-slate-800">{{ item.title }}</p>
        <p v-if="!dense && item.detail" class="mt-0.5 truncate text-[11px] text-slate-400">
          {{ item.detail }}
        </p>
      </div>

      <span class="flex-none font-mono text-xs tabular-nums text-slate-400">{{ item.time }}</span>
    </li>
  </ul>
</template>
