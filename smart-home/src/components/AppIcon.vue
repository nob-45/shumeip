<script setup>
const props = defineProps({
  name: { type: String, required: true },
  size: { type: [Number, String], default: 20 },
  stroke: { type: [Number, String], default: 1.7 }
})

const paths = {
  camera:
    '<path d="M3 8.5A2.5 2.5 0 0 1 5.5 6h7.2c1.1 0 2.1.7 2.4 1.7l.3 1.1" /><path d="M3 8.5v8A2.5 2.5 0 0 0 5.5 19h10.3a2.5 2.5 0 0 0 2.4-1.8l1.1-3.6" /><path d="m15.7 8.8 4.2-2.3a1 1 0 0 1 1.5.9v6.9a1 1 0 0 1-1.5.9l-4.2-2.3z" />',
  thermometer:
    '<path d="M13.5 14.6V5a2.5 2.5 0 0 0-5 0v9.6a4.5 4.5 0 1 0 5 0z" /><path d="M11 9v6.2" />',
  chat:
    '<path d="M20.5 11.5c0 4.1-3.8 7.4-8.5 7.4-1 0-2-.15-2.9-.42L4.5 20l1.1-3.4C4.3 15.4 3.5 13.5 3.5 11.5c0-4.1 3.8-7.4 8.5-7.4s8.5 3.3 8.5 7.4z" /><path d="M9 11h.01M12 11h.01M15 11h.01" />',
  share:
    '<path d="M14 4h6v6" /><path d="M20 4 11 13" /><path d="M19 14.5V18a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h3.5" />',
  more:
    '<circle cx="6" cy="12" r="1.3" fill="currentColor" stroke="none" /><circle cx="12" cy="12" r="1.3" fill="currentColor" stroke="none" /><circle cx="18" cy="12" r="1.3" fill="currentColor" stroke="none" />',
  user:
    '<circle cx="12" cy="8" r="3.6" /><path d="M4.8 20c.6-3.5 3.5-5.6 7.2-5.6s6.6 2.1 7.2 5.6" />',
  mic:
    '<rect x="9" y="3" width="6" height="10.5" rx="3" /><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0" /><path d="M12 18v3" /><path d="M8.8 21h6.4" />',
  'chevron-right': '<path d="m9 6 6 6-6 6" />',
  'chevron-down': '<path d="m6 9 6 6 6-6" />',
  bell: '<path d="M18 8.6a6 6 0 1 0-12 0c0 4.2-1.5 5.4-1.5 5.4h15S18 12.8 18 8.6z" /><path d="M10 18a2.2 2.2 0 0 0 4 0" />',
  alert:
    '<path d="M12 3.6 2.6 20h18.8L12 3.6z" /><path d="M12 9.5v4.2" /><circle cx="12" cy="16.8" r=".9" fill="currentColor" stroke="none" />',
  info: '<circle cx="12" cy="12" r="9" /><path d="M12 11v5.5" /><circle cx="12" cy="7.8" r=".9" fill="currentColor" stroke="none" />',
  check: '<circle cx="12" cy="12" r="9" /><path d="m8.4 12.2 2.5 2.5 4.8-5" />',
  play: '<path d="M8 5.5v13l11-6.5-11-6.5z" />',
  pause: '<path d="M9 5v14M15 5v14" />',
  record: '<circle cx="12" cy="12" r="7" fill="currentColor" stroke="none" />',
  expand: '<path d="M9 4H5a1 1 0 0 0-1 1v4M15 4h4a1 1 0 0 1 1 1v4M9 20H5a1 1 0 0 1-1-1v-4M15 20h4a1 1 0 0 0 1-1v-4" />',
  wifi: '<path d="M4 9.5a13 13 0 0 1 16 0" /><path d="M7 13a8.5 8.5 0 0 1 10 0" /><path d="M10 16.5a4 4 0 0 1 4 0" /><circle cx="12" cy="19.6" r=".9" fill="currentColor" stroke="none" />',
  shield: '<path d="M12 3.5 5 6.2v5.1c0 4.4 3 7.6 7 9.2 4-1.6 7-4.8 7-9.2V6.2L12 3.5z" /><path d="m9 12 2.2 2.2 4-4.2" />',
  clock: '<circle cx="12" cy="12" r="9" /><path d="M12 7.2V12l3.2 2" />',
  droplet: '<path d="M12 3.4s5.4 6 5.4 9.7a5.4 5.4 0 0 1-10.8 0C6.6 9.4 12 3.4 12 3.4z" />',
  wind: '<path d="M3 8.5h9.5A2.8 2.8 0 1 0 9.8 5" /><path d="M3 13h13.5a2.6 2.6 0 1 1-2.5 3.3" /><path d="M3 17.5h5.5" />',
  leaf: '<path d="M20 4c0 8.5-5.2 12.6-11.6 12.6H4.8C4.8 8.9 10 4 20 4z" /><path d="M4 20c1.6-4.4 4.6-7.4 9-9" />',
  bulb: '<path d="M9 18h6" /><path d="M10 21h4" /><path d="M8 13.5A6 6 0 1 1 16 13.5c-.9.8-1.3 1.6-1.3 2.5H9.3c0-.9-.4-1.7-1.3-2.5z" />',
  lock: '<rect x="5" y="10.5" width="14" height="10" rx="2.4" /><path d="M8.5 10.5V7.8a3.5 3.5 0 0 1 7 0v2.7" /><path d="M12 14.6v2" />',
  activity: '<path d="M3 12h4l2.5-6 4 12 2.5-6h5" />',
  volume: '<path d="M4 9.5h3L12 5v14L7 14.5H4z" /><path d="M15.5 9a4.2 4.2 0 0 1 0 6" /><path d="M18 6.5a7.5 7.5 0 0 1 0 11" />',
  settings:
    '<circle cx="12" cy="12" r="3" /><path d="M19.3 14.4a1.7 1.7 0 0 0 .3 1.9l.1.1a2 2 0 1 1-2.9 2.9l-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.9.3l-.1.1a2 2 0 1 1-2.9-2.9l.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.9l-.1-.1a2 2 0 1 1 2.9-2.9l.1.1a1.7 1.7 0 0 0 1.9.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.9-.3l.1-.1a2 2 0 1 1 2.9 2.9l-.1.1a1.7 1.7 0 0 0-.3 1.9V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" />',
  send: '<path d="M20 4 4 10.8l6.2 2.4M20 4l-3.8 16-5.9-6.8M20 4 10.2 13.2v6.2l3.9-5.2" />',
  sparkles:
    '<path d="M12 3.5 13.6 9 19 10.6 13.6 12.2 12 17.7 10.4 12.2 5 10.6 10.4 9z" /><path d="M18.5 15.5l.7 2.3 2.3.7-2.3.7-.7 2.3-.7-2.3-2.3-.7 2.3-.7z" />',
  download: '<path d="M12 4v10.5" /><path d="m7.5 11 4.5 4.5L16.5 11" /><path d="M5 19.5h14" />',
  moon: '<path d="M20 14.5A8.2 8.2 0 0 1 9.5 4a8.4 8.4 0 1 0 10.5 10.5z" />',
  sun: '<circle cx="12" cy="12" r="4" /><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.2 5.2l1.4 1.4M17.4 17.4l1.4 1.4M18.8 5.2l-1.4 1.4M6.6 17.4l-1.4 1.4" />',
  snapshot: '<rect x="3.5" y="6.5" width="17" height="13" rx="3" /><circle cx="12" cy="13" r="3.4" /><path d="M8.5 6.5 9.8 4h4.4l1.3 2.5" />',
  grid: '<rect x="4" y="4" width="7" height="7" rx="2" /><rect x="13" y="4" width="7" height="7" rx="2" /><rect x="4" y="13" width="7" height="7" rx="2" /><rect x="13" y="13" width="7" height="7" rx="2" />',
  plus: '<path d="M12 5v14M5 12h14" />',
  trash: '<path d="M4.5 7h15" /><path d="M9.5 7V4.8h5V7" /><path d="M6.5 7l.9 12.2A1.8 1.8 0 0 0 9.2 21h5.6a1.8 1.8 0 0 0 1.8-1.8L17.5 7" />',
  search: '<circle cx="11" cy="11" r="6.5" /><path d="m16 16 4 4" />',
  heart:
    '<path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1L12 21.2l7.8-7.8 1-1a5.5 5.5 0 0 0 0-7.8z" />',
  radar:
    '<circle cx="12" cy="12" r="9" /><circle cx="12" cy="12" r="4.6" /><path d="M12 12 18.4 5.6" /><circle cx="15.4" cy="15.4" r="1.2" fill="currentColor" stroke="none" />',
  pulse:
    '<path d="M3 13h3.4l1.8-5.4L12 18l2.2-7 1.4 2h2.4" /><path d="M3 12.5h18" opacity=".22" />',
  phone:
    '<path d="M6.6 3.6 9.2 6.2a1.2 1.2 0 0 1 0 1.7L7.8 9.3a12.8 12.8 0 0 0 6.9 6.9l1.4-1.4a1.2 1.2 0 0 1 1.7 0l2.6 2.6a1.2 1.2 0 0 1 0 1.7l-1.5 1.5c-.9.9-2.2 1.2-3.4.8A18.8 18.8 0 0 1 3.1 9.1c-.4-1.2-.1-2.5.8-3.4l1.5-1.5a1.2 1.2 0 0 1 1.2-.6z" />',
  battery:
    '<rect x="2.5" y="8" width="16" height="8.5" rx="2.2" /><path d="M21 10.8v3" /><rect x="5" y="10.5" width="4" height="3.5" rx="1" fill="currentColor" stroke="none" />',
  close: '<path d="M6 6l12 12M18 6 6 18" />'
}

const inner = paths[props.name] || ''
</script>

<template>
  <svg
    class="app-icon"
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    :stroke-width="stroke"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    v-html="inner"
  />
</template>

<style scoped>
.app-icon {
  display: block;
  flex: none;
}
</style>
