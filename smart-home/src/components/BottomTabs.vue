<script setup>
import AppIcon from './AppIcon.vue'
import { navRoutes } from '../router'
import { unresolvedAlerts } from '../alerts'

const navIcon = { camera: 'camera', sensors: 'thermometer', chat: 'chat', alerts: 'bell' }
</script>

<template>
  <!-- 底部导航：普通文档流布局，无底色、无边框，直接贴合水面背景 -->
  <nav
    class="relative z-20 w-full flex-none"
    aria-label="主导航"
    style="padding-bottom: env(safe-area-inset-bottom, 0px)"
  >
    <div class="mx-auto grid h-16 w-full grid-cols-4 items-center gap-1 px-6">
      <router-link
        v-for="item in navRoutes"
        :key="item.path"
        :to="item.path"
        class="group relative flex h-14 flex-col items-center justify-center gap-1 rounded-xl text-slate-800 drop-shadow-sm transition-all duration-200 hover:text-slate-900"
        active-class="is-active"
      >
        <span class="relative grid h-7 w-11 place-items-center">
          <AppIcon :name="navIcon[item.name] || 'activity'" :size="20" />
          <span
            v-if="item.name === 'alerts' && unresolvedAlerts.length"
            class="absolute -right-0.5 -top-1.5 grid h-4 min-w-4 place-items-center rounded-full bg-rose-500 px-1 text-[10px] font-bold leading-none text-white ring-2 ring-white/80"
            :aria-label="`${unresolvedAlerts.length} 条未处理告警`"
          >
            {{ unresolvedAlerts.length }}
          </span>
        </span>
        <span class="text-[11px] font-medium tracking-tight">{{ item.meta.label }}</span>
      </router-link>
    </div>
  </nav>
</template>

<style scoped>
.is-active {
  color: #0369a1;
}

.is-active > span:last-child {
  font-weight: 600;
}
</style>
