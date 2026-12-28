import { reactive, readonly } from 'vue'

/**
 * 实时数据单例：整个应用共享一条 WebSocket。
 *
 * 设计要点
 * --------
 * * 指数退避重连 + 心跳看门狗（树莓派掉线/休眠时能自愈）。
 * * 帧消息用 requestAnimationFrame 合并：网络抖动时只解码最新一帧，
 *   避免 `img.src` 被高频替换造成解码风暴。
 * * 页面隐藏或用户手动暂停时发送 `pause`，服务端随即停止渲染热力图，
 *   既省树莓派 CPU 也省流量；恢复可见后自动 `resume`。
 * * `history` 保留最近 30 条传感器读数，供曲线组件使用。
 */

const MAX_HISTORY = 30
const WS_PATH = '/ws'

const state = reactive({
  status: 'idle', // idle | connecting | reconnecting | open
  connected: false,
  hello: null,
  // 当前画面模式：heatmap_only（本地热力图）/ real_camera（原始画面直通）
  privacy: '',
  sensors: null,
  frame: null,
  stats: null,
  fps: 0,
  latencyMs: 0,
  rttMs: 0,
  lastMessageAt: 0,
  lastFrameAt: 0,
  lastSensorAt: 0,
  attempts: 0,
  error: '',
  paused: false,
  autoPaused: false
})

const history = reactive({
  labels: [],
  temp: [],
  hum: [],
  co: [],
  water: [],
  heart: []
})

let socket = null
let started = false
let reconnectTimer = 0
let heartbeatTimer = 0
let watchdogTimer = 0
let rafId = 0
let pendingFrame = null
let lastPingAt = 0
let clockOffset = null
let pauseSent = null
let frameTimes = []

// --------------------------------------------------------------------- transport
let discoveredUrl = null
let discovery = null

function sameOriginUrl() {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${window.location.host}${WS_PATH}`
}

/**
 * 解析 WebSocket 地址。
 *
 * 优先级：`VITE_WS_URL` → 同源 `/ws`（vite 代理 / 单端口部署）。
 * 用 Python 服务托管 `dist` 时，网页在 `--http-port`（默认 8080）、推流在
 * `--port`（默认 8000），两者端口不同；此时读取同源 `/health` 拿到的
 * `ws_port` / `ws_path` 自动切换，无需手工配置。
 */
async function resolveUrl() {
  const explicit = import.meta.env.VITE_WS_URL
  if (explicit) return explicit
  const fallback = sameOriginUrl()
  const proto = typeof window === 'undefined' ? '' : window.location.protocol
  // file:/其它协议没有同源 /health 可探；http 与 https 都走一次发现（https 下自动拼 wss）
  if (proto !== 'http:' && proto !== 'https:') return fallback
  if (discoveredUrl) return discoveredUrl
  if (discovery) return discovery

  discovery = (async () => {
    try {
      const controller = new AbortController()
      const timer = window.setTimeout(() => controller.abort(), 1200)
      const res = await fetch('/health', { cache: 'no-store', signal: controller.signal })
      window.clearTimeout(timer)
      if (!res.ok) return fallback
      const info = await res.json()
      const port = Number(info.ws_port)
      const path = typeof info.ws_path === 'string' && info.ws_path ? info.ws_path : WS_PATH
      const pagePort = Number(window.location.port || (window.location.protocol === 'https:' ? 443 : 80))
      if (!port || port === pagePort) return fallback
      return `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.hostname}:${port}${path}`
    } catch {
      return fallback
    } finally {
      discovery = null
    }
  })()

  discoveredUrl = await discovery
  return discoveredUrl
}

function withToken(url) {
  const token = import.meta.env.VITE_WS_TOKEN
  if (!token) return url
  return `${url}${url.includes('?') ? '&' : '?'}token=${encodeURIComponent(token)}`
}

function send(payload) {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false
  try {
    socket.send(JSON.stringify(payload))
    return true
  } catch {
    return false
  }
}

function effectivePaused() {
  return state.paused || state.autoPaused
}

function syncPause(force = false) {
  const want = effectivePaused()
  if (!force && pauseSent === want) return
  pauseSent = want
  send({ type: want ? 'pause' : 'resume' })
}

function startHeartbeat() {
  stopHeartbeat()
  heartbeatTimer = window.setInterval(() => {
    if (!socket || socket.readyState !== WebSocket.OPEN) return
    lastPingAt = Date.now()
    send({ type: 'ping', ts: lastPingAt })
  }, 4000)
  watchdogTimer = window.setInterval(() => {
    if (!socket || socket.readyState !== WebSocket.OPEN) return
    if (Date.now() - state.lastMessageAt > 12000) {
      state.error = '心跳超时，正在重连'
      try {
        socket.close()
      } catch {
        /* ignore */
      }
    }
  }, 3000)
}

function stopHeartbeat() {
  window.clearInterval(heartbeatTimer)
  window.clearInterval(watchdogTimer)
  heartbeatTimer = 0
  watchdogTimer = 0
}

function scheduleReconnect() {
  if (!started) return
  window.clearTimeout(reconnectTimer)
  state.attempts += 1
  const backoff = Math.min(15000, 500 * 2 ** Math.min(state.attempts, 5))
  const delay = backoff + Math.random() * 400
  reconnectTimer = window.setTimeout(connect, delay)
}

// --------------------------------------------------------------------- history
function round(value, digits = 0) {
  const n = Number(value)
  if (!Number.isFinite(n)) return 0
  const f = 10 ** digits
  return Math.round(n * f) / f
}

function pushHistory(data) {
  history.labels.push(new Date().toLocaleTimeString('zh-CN', { hour12: false }))
  history.temp.push(round(data.temperature_c, 1))
  history.hum.push(round(data.humidity_pct, 0))
  history.co.push(round(data.co_ppm, 2))
  history.water.push(round(data.water_level_pct, 0))
  history.heart.push(round(data.heart_rate_bpm, 0))
  while (history.labels.length > MAX_HISTORY) {
    history.labels.shift()
    history.temp.shift()
    history.hum.shift()
    history.co.shift()
    history.water.shift()
    history.heart.shift()
  }
}

// --------------------------------------------------------------------- frames
function queueFrame(msg) {
  pendingFrame = msg
  if (!rafId) rafId = window.requestAnimationFrame(flushFrame)
}

function flushFrame() {
  rafId = 0
  const msg = pendingFrame
  pendingFrame = null
  if (!msg) return

  frameTimes.push(performance.now())
  while (frameTimes.length && performance.now() - frameTimes[0] > 2000) frameTimes.shift()
  const span = frameTimes.length > 1 ? frameTimes[frameTimes.length - 1] - frameTimes[0] : 0
  state.fps = span > 0 ? ((frameTimes.length - 1) * 1000) / span : 0

  if (msg.ts && clockOffset !== null) {
    const oneWay = Date.now() + clockOffset - msg.ts
    state.latencyMs = Math.min(9999, Math.max(0, Math.round(oneWay)))
  }

  state.frame = {
    img: msg.img,
    seq: msg.seq,
    ts: msg.ts,
    w: msg.w,
    h: msg.h,
    bytes: msg.bytes,
    render_ms: msg.render_ms,
    privacy: msg.privacy
  }
  if (msg.privacy) state.privacy = msg.privacy
  state.lastFrameAt = Date.now()
}

// --------------------------------------------------------------------- messages
function onMessage(event) {
  if (typeof event.data !== 'string') return
  let msg
  try {
    msg = JSON.parse(event.data)
  } catch {
    return
  }
  state.lastMessageAt = Date.now()

  switch (msg.type) {
    case 'hello':
      state.hello = msg
      if (msg.privacy) state.privacy = msg.privacy
      break
    case 'privacy':
      // 服务端广播的画面模式切换：先清掉旧帧，避免新旧内容/标签不一致
      state.hello = { ...(state.hello || {}), privacy: msg.privacy, config: msg.config || state.hello?.config }
      state.privacy = msg.privacy
      state.frame = null
      state.lastFrameAt = 0
      break
    case 'sensors':
      state.sensors = msg.data
      state.lastSensorAt = Date.now()
      pushHistory(msg.data)
      break
    case 'frame':
      queueFrame(msg)
      break
    case 'stats':
      state.stats = msg
      break
    case 'pong': {
      const now = Date.now()
      const sentAt = Number(msg.ts) || lastPingAt
      if (sentAt) state.rttMs = Math.max(0, Math.round(now - sentAt))
      if (msg.server_ts && sentAt) {
        const rtt = now - sentAt
        clockOffset = msg.server_ts + rtt / 2 - now
        state.latencyMs = Math.min(9999, Math.max(0, Math.round(rtt / 2)))
      }
      break
    }
    case 'error':
      state.error = msg.message || '服务端错误'
      break
    default:
      break
  }
}

// --------------------------------------------------------------------- lifecycle
let connectToken = 0

function connect() {
  if (typeof window === 'undefined' || !started) return
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return

  window.clearTimeout(reconnectTimer)
  state.status = state.attempts > 0 ? 'reconnecting' : 'connecting'
  state.error = ''

  const token = ++connectToken
  resolveUrl()
    .then((url) => {
      if (token !== connectToken || !started) return
      openSocket(withToken(url))
    })
    .catch(() => {
      if (token !== connectToken) return
      state.error = '无法解析服务地址'
      state.status = 'reconnecting'
      scheduleReconnect()
    })
}

function openSocket(url) {
  let ws
  try {
    ws = new WebSocket(url)
  } catch (err) {
    state.error = err instanceof Error ? err.message : '无法创建 WebSocket'
    state.status = 'reconnecting'
    scheduleReconnect()
    return
  }
  socket = ws

  ws.onopen = () => {
    state.connected = true
    state.status = 'open'
    state.attempts = 0
    state.error = ''
    state.lastMessageAt = Date.now()
    state.fps = 0
    frameTimes = []
    pauseSent = null
    send({ type: 'hello', client: 'web-ui' })
    startHeartbeat()
    syncPause(true)
  }

  ws.onmessage = onMessage

  ws.onerror = () => {
    state.error = '网络异常'
  }

  ws.onclose = () => {
    if (socket === ws) socket = null
    state.connected = false
    state.status = 'reconnecting'
    stopHeartbeat()
    pendingFrame = null
    window.cancelAnimationFrame(rafId)
    rafId = 0
    scheduleReconnect()
  }
}

function onVisibility() {
  state.autoPaused = document.hidden
  syncPause()
}

function start() {
  if (started || typeof window === 'undefined') return
  started = true
  state.autoPaused = document.hidden
  document.addEventListener('visibilitychange', onVisibility)
  window.addEventListener('online', connect)
  connect()
}

function stop() {
  started = false
  connectToken += 1
  document.removeEventListener('visibilitychange', onVisibility)
  window.removeEventListener('online', connect)
  window.clearTimeout(reconnectTimer)
  stopHeartbeat()
  window.cancelAnimationFrame(rafId)
  rafId = 0
  pendingFrame = null
  const ws = socket
  socket = null
  if (ws) {
    try {
      ws.close()
    } catch {
      /* ignore */
    }
  }
  state.connected = false
  state.status = 'idle'
}

export function useLiveFeed() {
  start()
  return {
    state: readonly(state),
    history,
    /** 用户手动暂停/恢复热力图（页面隐藏时另有自动暂停） */
    togglePause() {
      state.paused = !state.paused
      syncPause()
      return state.paused
    },
    /** 立即重连（例如用户点了“重试”） */
    reconnect() {
      state.attempts = 0
      window.clearTimeout(reconnectTimer)
      // 重新发现地址：端口/路径可能已经变化（切换了服务端参数）
      discoveredUrl = null
      discovery = null
      if (socket && socket.readyState === WebSocket.OPEN) return
      connect()
    },
    /**
     * 切换画面模式：`real_camera`（原始画面）/ `heatmap_only`（本地热力图）。
     * 服务端会广播 `privacy` 消息给所有客户端；返回是否成功发出请求。
     */
    setPrivacy(mode) {
      if (mode !== 'real_camera' && mode !== 'heatmap_only') return false
      return send({ type: 'set_privacy', mode })
    },
    sendPing() {
      lastPingAt = Date.now()
      send({ type: 'ping', ts: lastPingAt })
    }
  }
}

if (import.meta.hot) {
  import.meta.hot.dispose(stop)
}
