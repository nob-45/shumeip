import { reactive, readonly } from 'vue'

/**
 * 本机摄像头 → 浏览器内渲染热力图（不经过树莓派）。
 *
 * 用途：摄像头还没接到树莓派时，先用打开网页的这台电脑/笔记本自带的摄像头
 * 把界面跑起来。处理链刻意对齐 `server/heatmap.py`：
 *
 *   video → 按 block 下采样（等价于马赛克）→ 亮度 → 两次盒式模糊混合（近似
 *   gaussian + glow）→ 逐帧对比度拉伸 → Turbo 伪彩 → JPEG dataURL
 *
 * 得到的是和 WS 帧同形状的对象 `{ img, w, h, ts, privacy: 'heatmap_only' }`，
 * 所以 `<img>` 那边不用改。原图只存在于这块 canvas 里，不会被上传/落盘。
 * 关掉开关后一切回到服务端推送的热力图，老流程不受影响。
 */

const WIDTH = 320
const HEIGHT = 240
const BLOCK = 8
const FPS = 6
const QUALITY = 0.72

const state = reactive({
  active: false,
  starting: false,
  error: '',
  frame: null,
  fps: 0,
  label: ''
})

let stream = null
let video = null
let grid = null
let gridCtx = null
let out = null
let outCtx = null
let timer = 0
let frameTimes = []
let seq = 0

// ------------------------------------------------------------------ turbo LUT
/** Google Turbo 的 5 阶多项式近似，系数与 server/heatmap.py 保持一致。 */
function turboLut(size = 256) {
  const lut = new Uint8Array(size * 3)
  for (let i = 0; i < size; i += 1) {
    const v = i / (size - 1)
    const v2 = v * v
    const v3 = v2 * v
    const v4 = v3 * v
    const v5 = v4 * v
    const r = 0.13572138 + 4.6153926 * v - 42.66032258 * v2 + 132.13108234 * v3 - 152.94239396 * v4 + 59.28637943 * v5
    const g = 0.09140261 + 2.19418839 * v + 4.84296658 * v2 - 14.18503333 * v3 + 4.27729857 * v4 + 2.82956604 * v5
    const b = 0.1066733 + 12.64194608 * v - 60.58204836 * v2 + 110.36276771 * v3 - 89.90310912 * v4 + 27.34824973 * v5
    lut[i * 3] = Math.min(255, Math.max(0, Math.round(r * 255)))
    lut[i * 3 + 1] = Math.min(255, Math.max(0, Math.round(g * 255)))
    lut[i * 3 + 2] = Math.min(255, Math.max(0, Math.round(b * 255)))
  }
  return lut
}

const LUT = turboLut()

// ------------------------------------------------------------------ 图像工具
/** 按 cover 规则取源矩形，避免 16:9 摄像头被拉扁。 */
function coverRect(vw, vh, cols, rows) {
  const target = cols / rows
  const srcRatio = vw / vh
  let sw = vw
  let sh = vh
  let sx = 0
  let sy = 0
  if (srcRatio > target) {
    sw = vh * target
    sx = (vw - sw) / 2
  } else if (srcRatio < target) {
    sh = vw / target
    sy = (vh - sh) / 2
  }
  return [sx, sy, sw, sh]
}

/** 一维盒式模糊（水平或垂直），边界按延伸处理。 */
function boxBlur(src, dst, w, h, radius, horizontal) {
  const span = radius * 2 + 1
  const len = horizontal ? w : h
  const lines = horizontal ? h : w
  for (let line = 0; line < lines; line += 1) {
    let sum = 0
    const at = (i) => {
      const idx = horizontal ? line * w + i : i * w + line
      return src[idx]
    }
    for (let i = -radius; i <= radius; i += 1) sum += at(Math.min(len - 1, Math.max(0, i)))
    for (let i = 0; i < len; i += 1) {
      const idx = horizontal ? line * w + i : i * w + line
      dst[idx] = sum / span
      const outIdx = Math.min(len - 1, Math.max(0, i - radius))
      const inIdx = Math.min(len - 1, Math.max(0, i + radius + 1))
      sum += at(inIdx) - at(outIdx)
    }
  }
}

function blur(src, w, h, radius) {
  const tmp = new Float32Array(src.length)
  const dst = new Float32Array(src.length)
  if (radius <= 0) {
    dst.set(src)
    return dst
  }
  boxBlur(src, tmp, w, h, radius, true)
  boxBlur(tmp, dst, w, h, radius, false)
  return dst
}

/** 逐帧对比度拉伸（对齐 ImageOps.autocontrast(cutoff=1) 的观感）。 */
function stretch(values) {
  const sorted = Float32Array.from(values).sort()
  const n = sorted.length
  const lo = sorted[Math.min(n - 1, Math.floor(n * 0.01))]
  const hi = sorted[Math.max(0, Math.ceil(n * 0.99) - 1)]
  const span = hi - lo
  const out = new Float32Array(n)
  if (span < 1e-3) {
    out.fill(0.5)
    return out
  }
  for (let i = 0; i < n; i += 1) {
    out[i] = Math.min(1, Math.max(0, (values[i] - lo) / span))
  }
  return out
}

// ------------------------------------------------------------------ 渲染一帧
function renderFrame() {
  if (!video || !gridCtx || !outCtx) return
  if (video.readyState < 2) return
  const vw = video.videoWidth
  const vh = video.videoHeight
  if (!vw || !vh) return

  const cols = grid.width
  const rows = grid.height

  // 1) 先缩到 block 网格：浏览器的平滑降采样≈块平均，天然就是马赛克
  const [sx, sy, sw, sh] = coverRect(vw, vh, cols, rows)
  gridCtx.imageSmoothingEnabled = true
  gridCtx.drawImage(video, sx, sy, sw, sh, 0, 0, cols, rows)

  const pixels = gridCtx.getImageData(0, 0, cols, rows)
  const data = pixels.data

  // 2) 亮度
  const lum = new Float32Array(cols * rows)
  for (let i = 0, p = 0; i < lum.length; i += 1, p += 4) {
    lum[i] = (0.299 * data[p] + 0.587 * data[p + 1] + 0.114 * data[p + 2]) / 255
  }

  // 3) 模糊 + 辉光（对应服务端的 GaussianBlur 混合）
  const soft = blur(lum, cols, rows, 1)
  const glow = blur(lum, cols, rows, 3)
  const mixed = new Float32Array(lum.length)
  for (let i = 0; i < lum.length; i += 1) mixed[i] = soft[i] * 0.65 + glow[i] * 0.35

  // 4) 对比度拉伸 + 5) 伪彩
  const norm = stretch(mixed)
  for (let i = 0, p = 0; i < norm.length; i += 1, p += 4) {
    const c = Math.min(255, Math.max(0, Math.round(norm[i] * 255))) * 3
    data[p] = LUT[c]
    data[p + 1] = LUT[c + 1]
    data[p + 2] = LUT[c + 2]
    data[p + 3] = 255
  }
  gridCtx.putImageData(pixels, 0, 0)

  // 6) 放大回 320x240：保留块状结构，边缘做一次轻微平滑，贴近服务端观感
  outCtx.imageSmoothingEnabled = true
  outCtx.imageSmoothingQuality = 'low'
  outCtx.drawImage(grid, 0, 0, grid.width, grid.height, 0, 0, out.width, out.height)

  const img = out.toDataURL('image/jpeg', QUALITY)
  seq += 1
  state.frame = {
    img,
    seq,
    ts: Date.now(),
    w: out.width,
    h: out.height,
    bytes: img.length,
    render_ms: 0,
    privacy: 'heatmap_only',
    local: true
  }

  frameTimes.push(performance.now())
  while (frameTimes.length && performance.now() - frameTimes[0] > 2000) frameTimes.shift()
  const span = frameTimes.length > 1 ? frameTimes[frameTimes.length - 1] - frameTimes[0] : 0
  state.fps = span > 0 ? ((frameTimes.length - 1) * 1000) / span : 0
}

// ------------------------------------------------------------------ 生命周期
function ensureCanvas() {
  if (out) return
  grid = document.createElement('canvas')
  grid.width = Math.ceil(WIDTH / BLOCK)
  grid.height = Math.ceil(HEIGHT / BLOCK)
  gridCtx = grid.getContext('2d', { willReadFrequently: true })

  out = document.createElement('canvas')
  out.width = WIDTH
  out.height = HEIGHT
  outCtx = out.getContext('2d')
  outCtx.fillStyle = '#020617'
  outCtx.fillRect(0, 0, out.width, out.height)
}

function describeError(err) {
  const name = err && err.name ? err.name : ''
  if (name === 'NotAllowedError' || name === 'SecurityError') {
    return '摄像头权限被拒绝，请在地址栏允许摄像头后重试'
  }
  if (name === 'NotFoundError' || name === 'OverconstrainedError') {
    return '没找到可用的摄像头'
  }
  if (name === 'NotReadableError') {
    return '摄像头被其他程序占用'
  }
  return (err && err.message) || '无法打开摄像头'
}

export async function startLocalCamera() {
  if (state.active || state.starting) return state.active
  state.error = ''

  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
    state.error = '当前浏览器不支持摄像头采集（需要新版 Chrome / Edge / Safari）'
    return false
  }
  if (typeof window !== 'undefined' && window.isSecureContext === false) {
    state.error =
      '当前是 http 明文页面，浏览器不允许调用摄像头。三选一：① 用 https:// 打开' +
      '（bash scripts/make-cert.sh 生成证书后加 --tls-cert/--tls-key）；' +
      '② 用 SSH 隧道映射到本机，改开 http://localhost:8080；' +
      '③ 给浏览器加参数 --unsafely-treat-insecure-origin-as-secure=' +
      window.location.origin
    return false
  }

  state.starting = true
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: 640 }, height: { ideal: 480 } },
      audio: false
    })
    const track = stream.getVideoTracks()[0]
    state.label = (track && track.label) || '本机摄像头'

    video = document.createElement('video')
    video.muted = true
    video.playsInline = true
    video.autoplay = true
    video.srcObject = stream
    video.style.position = 'fixed'
    video.style.width = '1px'
    video.style.height = '1px'
    video.style.opacity = '0'
    video.style.pointerEvents = 'none'
    video.style.left = '-10px'
    video.style.top = '-10px'
    document.body.appendChild(video)

    await video.play()
    ensureCanvas()

    frameTimes = []
    seq = 0
    renderFrame()
    timer = window.setInterval(renderFrame, Math.round(1000 / FPS))
    state.active = true
    return true
  } catch (err) {
    state.error = describeError(err)
    stopLocalCamera()
    return false
  } finally {
    state.starting = false
  }
}

export function stopLocalCamera() {
  window.clearInterval(timer)
  timer = 0
  if (video) {
    try {
      video.pause()
    } catch {
      /* ignore */
    }
    video.srcObject = null
    video.remove()
    video = null
  }
  if (stream) {
    stream.getTracks().forEach((t) => t.stop())
    stream = null
  }
  state.active = false
  state.starting = false
  state.fps = 0
  state.frame = null
  state.label = ''
  frameTimes = []
}

export async function toggleLocalCamera() {
  if (state.active) {
    stopLocalCamera()
    return false
  }
  return startLocalCamera()
}

export function useLocalCamera() {
  return {
    state: readonly(state),
    start: startLocalCamera,
    stop: stopLocalCamera,
    toggle: toggleLocalCamera
  }
}

if (import.meta.hot) {
  import.meta.hot.dispose(stopLocalCamera)
}
