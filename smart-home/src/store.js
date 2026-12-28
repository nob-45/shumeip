import { reactive, readonly } from 'vue'

/**
 * 全局演示状态。
 * 这里的数据全部是本地模拟数据，暂时不接入云端 / 后端。
 */
const state = reactive({
  device: {
    name: '智护安康',
    connected: true,
    network: 'RFC'
  },
  user: {
    name: 'Alex',
    avatar:
      'data:image/svg+xml;utf8,' +
      encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
        <defs><linearGradient id="bg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#c9d6e8"/><stop offset="1" stop-color="#8fa6c4"/></linearGradient></defs>
        <rect width="64" height="64" fill="url(#bg)"/>
        <circle cx="32" cy="25" r="12" fill="#f3d2b6"/>
        <path d="M20 23 a12 12 0 0 1 24 0 c-6-3-16-3-24 0z" fill="#5a4636"/>
        <path d="M12 64 c0-12 9-20 20-20 s20 8 20 20z" fill="#3f4a5c"/>
      </svg>`)
  }
})

export function useAppState() {
  return readonly(state)
}

export function setConnected(value) {
  state.device.connected = value
}

export function setNetwork(value) {
  state.device.network = value
}
