<script setup>
import AppHeader from './components/AppHeader.vue'
import BottomTabs from './components/BottomTabs.vue'
import AlertToaster from './components/AlertToaster.vue'
import WaterBackground from './components/WaterBackground.vue'
</script>

<template>
  <div class="relative flex h-full flex-col">
    <!-- 全屏水面 shader 背景 -->
    <WaterBackground />

    <!-- 浅色遮罩：保证医疗 SaaS 的白净底色与文字可读性 -->
    <div class="water-veil pointer-events-none fixed inset-0 z-0"></div>

    <div class="relative z-10 flex h-full min-h-0 flex-col">
      <AppHeader />
      <!-- 顶栏已悬浮：主内容区靠 padding-top 让出高度，底部栏回归普通文档流 -->
      <main class="app-main relative min-h-0 flex-1 pt-16">
        <router-view v-slot="{ Component }">
          <transition name="page-fade" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </main>
      <BottomTabs />
      <AlertToaster />
    </div>
  </div>
</template>

<style scoped>
/* 水面之上的浅色薄纱：越往下越实，保持卡片区域的整洁 */
.water-veil {
  background:
    linear-gradient(180deg, rgba(248, 250, 252, 0.62) 0%, rgba(248, 250, 252, 0.76) 50%, rgba(248, 250, 252, 0.86) 100%);
  backdrop-filter: blur(2px) saturate(0.9);
}

.page-fade-enter-active,
.page-fade-leave-active {
  transition: opacity 0.2s ease, transform 0.2s ease;
}

.page-fade-enter-from {
  opacity: 0;
  transform: translateY(6px);
}

.page-fade-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}

@media (max-width: 1100px) {
  .app-main {
    overflow-y: auto;
    -webkit-overflow-scrolling: touch;
  }

  .page-fade-enter-from,
  .page-fade-leave-to {
    transform: none;
  }
}
</style>
