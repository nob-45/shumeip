<script setup>
import { computed } from 'vue'

const props = defineProps({
  detected: { type: Boolean, default: true },
  distance: { type: Number, default: 2.4 },
  maxDistance: { type: Number, default: 6 },
  size: { type: Number, default: 128 },
  label: { type: String, default: '' },
  showCaption: { type: Boolean, default: true }
})

const dot = computed(() => {
  const ratio = Math.min(Math.max(props.distance / props.maxDistance, 0.12), 1)
  const r = 18 + ratio * 42
  const angle = (-38 * Math.PI) / 180
  return {
    x: 80 + r * Math.cos(angle),
    y: 80 + r * Math.sin(angle)
  }
})

const caption = computed(() => {
  if (props.label) return props.label
  return props.detected ? '已检测到人体' : '当前无人 · 待机'
})
</script>

<template>
  <div
    class="radar"
    :class="{ 'is-active': detected }"
    :style="{ width: `${size}px`, height: `${size}px` }"
  >
    <svg viewBox="0 0 160 160" class="radar-svg" role="img" :aria-label="caption">
      <defs>
        <radialGradient id="radar-bg" cx="0.5" cy="0.45" r="0.6">
          <stop offset="0%" stop-color="#ffffff" />
          <stop offset="65%" stop-color="#f5f8fe" />
          <stop offset="100%" stop-color="#eef3fc" />
        </radialGradient>
        <linearGradient id="radar-sweep" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0%" stop-color="#3d7bf2" stop-opacity="0.42" />
          <stop offset="100%" stop-color="#3d7bf2" stop-opacity="0" />
        </linearGradient>
      </defs>

      <circle cx="80" cy="80" r="74" fill="url(#radar-bg)" />
      <g fill="none" stroke="#d3ddec" stroke-width="1.1">
        <circle cx="80" cy="80" r="66" />
        <circle cx="80" cy="80" r="46" stroke-dasharray="2 5" />
        <circle cx="80" cy="80" r="26" stroke-dasharray="2 5" />
      </g>
      <g stroke="#e1e8f3" stroke-width="1">
        <line x1="80" y1="12" x2="80" y2="148" />
        <line x1="12" y1="80" x2="148" y2="80" />
      </g>

      <g class="sweep">
        <path d="M80 80 L80 14 A66 66 0 0 1 139 43 Z" fill="url(#radar-sweep)" />
        <line x1="80" y1="80" x2="80" y2="14" stroke="#4d83ea" stroke-width="1.3" opacity="0.75" />
      </g>

      <g v-if="detected">
        <circle :cx="dot.x" :cy="dot.y" r="16" fill="#3d7bf2" opacity="0.12" class="ping" />
        <circle :cx="dot.x" :cy="dot.y" r="9" fill="none" stroke="#3d7bf2" stroke-width="1.2" opacity="0.4" />
        <circle :cx="dot.x" :cy="dot.y" r="5" fill="#3d7bf2" stroke="#fff" stroke-width="1.6" />
      </g>

      <circle cx="80" cy="80" r="2.6" fill="#b9c6d8" />
    </svg>
    <span v-if="showCaption" class="radar-caption">{{ caption }}</span>
  </div>
</template>

<style scoped>
.radar {
  position: relative;
  flex: none;
  display: grid;
  place-items: center;
  filter: drop-shadow(0 6px 16px rgba(61, 123, 242, 0.12));
}

.radar-svg {
  width: 100%;
  height: 100%;
  display: block;
  overflow: visible;
}

.sweep {
  transform-origin: 80px 80px;
  animation: radar-spin 4.5s linear infinite;
}

.radar:not(.is-active) .sweep {
  animation-play-state: paused;
  opacity: 0.35;
}

.ping {
  transform-origin: center;
  animation: radar-ping 2.4s ease-out infinite;
}

.radar-caption {
  position: absolute;
  bottom: -4px;
  left: 50%;
  transform: translateX(-50%);
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-3);
  letter-spacing: 0.02em;
  white-space: nowrap;
}

.radar.is-active .radar-caption {
  color: #2f6ae0;
}

@keyframes radar-spin {
  to {
    transform: rotate(360deg);
  }
}

@keyframes radar-ping {
  0% {
    opacity: 0.55;
    transform: scale(0.7);
  }
  70% {
    opacity: 0;
    transform: scale(1.5);
  }
  100% {
    opacity: 0;
    transform: scale(1.5);
  }
}
</style>
