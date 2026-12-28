<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'
import {
  ShaderFitOptions,
  ShaderMount,
  getShaderColorFromString,
  waterFragmentShader
} from '@paper-design/shaders'

const props = defineProps({
  /** 0 可以冻结画面（也会尊重系统的减少动态效果设置） */
  speed: { type: Number, default: 1.24 },
  /** 遮罩控制明暗，这里只控制 shader 整体透明度 */
  opacity: { type: Number, default: 1 }
})

const host = ref(null)
let mount = null
let disposed = false

/* 1×1 全透明纹理：让 water shader 只渲染水波与焦散，不再依赖任何图片 */
function createEmptyTexture() {
  const canvas = document.createElement('canvas')
  canvas.width = 1
  canvas.height = 1
  const ctx = canvas.getContext('2d')
  ctx.clearRect(0, 0, 1, 1)
  const image = new Image()
  image.src = canvas.toDataURL('image/png')
  return image
}

onMounted(async () => {
  if (!host.value) return

  const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches

  const emptyTexture = createEmptyTexture()
  try {
    await emptyTexture.decode()
  } catch {
    /* 极少数环境 decode 失败，也继续尝试挂载 */
  }
  if (disposed || !host.value) return

  try {
    mount = new ShaderMount(
      host.value,
      waterFragmentShader,
      {
        u_image: emptyTexture,
        u_colorBack: getShaderColorFromString('#448bab'),
        u_colorHighlight: getShaderColorFromString('#b5e8bd'),
        u_highlights: 1,
        u_layering: 0.42,
        u_edges: 0,
        u_waves: 0.5,
        u_caustic: 0,
        u_size: 1.9,
        u_fit: ShaderFitOptions.cover,
        u_scale: 0.76,
        u_rotation: 0,
        u_originX: 0.5,
        u_originY: 0.5,
        u_offsetX: 0,
        u_offsetY: 0,
        u_worldWidth: 0,
        u_worldHeight: 0
      },
      { alpha: false, antialias: false, depth: false, stencil: false },
      reduced ? 0 : props.speed,
      0,
      1,
      2_000_000
    )
  } catch (error) {
    // WebGL 不可用时保留 CSS 渐变兜底
    console.warn('[water] shader unavailable, using gradient fallback', error)
  }
})

onBeforeUnmount(() => {
  disposed = true
  mount?.dispose?.()
  mount = null
})
</script>

<template>
  <div class="water-bg pointer-events-none fixed inset-0 z-0 overflow-hidden" :style="{ opacity }">
    <div ref="host" class="h-full w-full"></div>
  </div>
</template>

<style scoped>
.water-bg {
  background: linear-gradient(160deg, #eef3f6 0%, #dbe6ec 45%, #c8d8e2 100%);
}

/* 只保留水波：轻微去饱和 + 提亮，避免颜色过艳影响阅读 */
.water-bg :deep(canvas) {
  display: block;
  filter: saturate(0.72) contrast(0.95) brightness(1.06);
}
</style>
