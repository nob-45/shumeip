<script setup>
import { computed } from 'vue'
import AppIcon from './AppIcon.vue'

const props = defineProps({
  title: { type: String, default: '' },
  icon: { type: String, default: '' },
  subtitle: { type: String, default: '' },
  bordered: { type: Boolean, default: true },
  bodyClass: { type: String, default: '' },
  tone: { type: String, default: 'blue' }
})

const TONES = {
  blue: 'bg-sky-50 text-sky-600',
  sky: 'bg-sky-50 text-sky-600',
  teal: 'bg-teal-50 text-teal-600',
  rose: 'bg-rose-50 text-rose-500',
  amber: 'bg-amber-50 text-amber-500',
  violet: 'bg-violet-50 text-violet-500',
  mint: 'bg-emerald-50 text-emerald-600',
  gray: 'bg-slate-100 text-slate-500'
}

const iconClass = computed(() => TONES[props.tone] || TONES.blue)
const bodyPad = computed(() => props.bodyClass || 'px-5 pb-5')
</script>

<template>
  <section class="surface flex min-h-0 flex-col">
    <header v-if="title" class="flex items-start justify-between gap-3 px-5 pb-3 pt-5">
      <div class="flex min-w-0 items-center gap-2.5">
        <span
          v-if="icon"
          class="grid h-8 w-8 flex-none place-items-center rounded-xl"
          :class="iconClass"
        >
          <AppIcon :name="icon" :size="16" />
        </span>
        <div class="min-w-0">
          <h2 class="truncate text-[15px] font-semibold tracking-tight text-slate-900">
            {{ title }}
          </h2>
          <p v-if="subtitle" class="mt-0.5 truncate text-[11px] text-slate-400">{{ subtitle }}</p>
        </div>
      </div>
      <div class="flex flex-none items-center gap-1">
        <slot name="actions" />
      </div>
    </header>
    <div class="min-h-0 flex-1" :class="bodyPad">
      <slot />
    </div>
  </section>
</template>
