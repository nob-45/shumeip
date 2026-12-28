import { computed, reactive } from 'vue'

const pad = (n) => String(n).padStart(2, '0')

export const clock = (ts = Date.now()) => {
  const d = new Date(ts)
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`
}

let seq = 0
const uid = (prefix) => {
  seq += 1
  return `${prefix}-${Date.now().toString(36)}${seq}`
}

/* 监护人 / 社区联系人 */
export const guardians = [
  {
    id: 'g1',
    name: '张伟',
    relation: '儿子 · 主监护人',
    phone: '138****6621',
    channels: ['App 推送', '电话'],
    online: true,
    primary: true
  },
  {
    id: 'g2',
    name: '李敏',
    relation: '女儿',
    phone: '139****3382',
    channels: ['短信'],
    online: false,
    primary: false
  },
  {
    id: 'g3',
    name: '社区值班',
    relation: '社区养老中心',
    phone: '0571-8888 0120',
    channels: ['电话'],
    online: true,
    primary: false
  }
]

/* 两条分流规则：设备异常先老人、危险事件直达监护人 */
export const alertRules = [
  {
    key: 'device',
    title: '设备异常',
    tag: '先老人，后监护人',
    tone: 'warn',
    steps: ['老人端提醒', '超时未确认', '升级监护人'],
    note: '摄像头离线、传感器电量低、门磁异常等；升级时同步社区值班'
  },
  {
    key: 'danger',
    title: '危险事件',
    tag: '直达监护人',
    tone: 'danger',
    steps: ['监护人 SOS', '社区值班', '老人端安抚'],
    note: '跌倒、心率不齐、一键求助等'
  }
]

export const typeMeta = {
  fall: { icon: 'user', label: '跌倒' },
  arrhythmia: { icon: 'heart', label: '心率异常' },
  sos: { icon: 'alert', label: '一键求助' },
  device: { icon: 'wifi', label: '设备异常' }
}

const now = Date.now()

const state = reactive({
  role: 'guardian',
  selectedId: 'AL-2041',
  alerts: [
    {
      id: 'AL-2041',
      type: 'fall',
      severity: 'critical',
      title: '卫生间检测到跌倒',
      detail: '雷达检测到人体倒地 42 秒未起身，已联动摄像头复核。',
      source: '卫生间 · 毫米波雷达',
      time: '20:36',
      ts: now - 60 * 1000,
      status: 'ack',
      stage: 'handling',
      assignee: '张伟',
      elderAck: false,
      guardianNotified: true,
      escalated: true,
      timeline: [
        { id: 't1', time: '20:36', actor: 'system', text: '检测到跌倒，置信度 96%', tone: 'danger' },
        {
          id: 't2',
          time: '20:36',
          actor: 'system',
          text: '已向监护人 张伟 发送 SOS（App 推送 + 电话）',
          tone: 'danger'
        },
        { id: 't3', time: '20:37', actor: 'system', text: '社区值班已同步，正在呼叫', tone: 'info' },
        { id: 't4', time: '20:37', actor: 'guardian', text: '张伟 已接单，正在回拨老人', tone: 'info' }
      ]
    },
    {
      id: 'AL-2040',
      type: 'arrhythmia',
      severity: 'critical',
      title: '检测到心律不齐',
      detail: '连续 3 分钟不规则心律，心率 118 BPM，超出个人基线。',
      source: '客厅 · 毫米波雷达',
      time: '20:22',
      ts: now - 14 * 60 * 1000,
      status: 'active',
      stage: 'sos',
      assignee: '张伟',
      elderAck: false,
      guardianNotified: true,
      escalated: false,
      timeline: [
        { id: 't1', time: '20:22', actor: 'system', text: '连续 3 分钟心律不齐，已超阈值', tone: 'danger' },
        {
          id: 't2',
          time: '20:22',
          actor: 'system',
          text: '已向监护人 张伟 发送 SOS（App 推送 + 电话）',
          tone: 'danger'
        },
        { id: 't3', time: '20:22', actor: 'system', text: '老人端已弹出安抚提示，等待回应', tone: 'info' }
      ]
    },
    {
      id: 'AL-2039',
      type: 'device',
      severity: 'warning',
      title: '客厅摄像头离线',
      detail: '设备 20 分钟未上报心跳，实时画面与移动侦测已失效。',
      source: '摄像头 · 客厅',
      time: '20:12',
      ts: now - 24 * 60 * 1000,
      status: 'active',
      stage: 'elder',
      assignee: '',
      elderAck: false,
      guardianNotified: false,
      escalated: false,
      escalateAt: now + 42 * 1000,
      timeline: [
        { id: 't1', time: '20:12', actor: 'system', text: '设备心跳丢失，判定为离线', tone: 'warning' },
        { id: 't2', time: '20:12', actor: 'system', text: '已推送老人端提醒，等待确认', tone: 'info' }
      ]
    },
    {
      id: 'AL-2038',
      type: 'device',
      severity: 'warning',
      title: '卧室传感器电量低',
      detail: '设备剩余电量 8%，预计 2 天后关机，需尽快更换电池。',
      source: '人体传感器 · 卧室',
      time: '19:40',
      ts: now - 56 * 60 * 1000,
      status: 'ack',
      stage: 'ack',
      assignee: '',
      elderAck: true,
      guardianNotified: true,
      escalated: true,
      timeline: [
        { id: 't1', time: '19:40', actor: 'system', text: '电量低于 10%，触发设备提醒', tone: 'warning' },
        { id: 't2', time: '19:40', actor: 'system', text: '已推送老人端提醒', tone: 'info' },
        { id: 't3', time: '19:44', actor: 'elder', text: '老人已确认，已同步监护人（低优先级）', tone: 'ok' }
      ]
    },
    {
      id: 'AL-2037',
      type: 'fall',
      severity: 'critical',
      title: '厨房检测到燃气浓度偏高',
      detail: '燃气传感器读数 1.2% LEL，已联动排风扇并关闭燃气阀。',
      source: '燃气传感器 · 厨房',
      time: '18:05',
      ts: now - 2.5 * 60 * 60 * 1000,
      status: 'resolved',
      stage: 'resolved',
      assignee: '张伟',
      elderAck: true,
      guardianNotified: true,
      escalated: true,
      timeline: [
        { id: 't1', time: '18:05', actor: 'system', text: '检测到燃气浓度偏高', tone: 'danger' },
        { id: 't2', time: '18:05', actor: 'system', text: '已关闭燃气阀并开启排风', tone: 'info' },
        { id: 't3', time: '18:09', actor: 'guardian', text: '张伟 已处理：确认老人安全，阀门已复位', tone: 'ok' }
      ]
    },
    {
      id: 'AL-2036',
      type: 'sos',
      severity: 'critical',
      title: '老人一键求助',
      detail: '老人端触发 SOS，主监护人已回拨确认安全。',
      source: '老人端 · 一键求助',
      time: '16:42',
      ts: now - 4 * 60 * 60 * 1000,
      status: 'resolved',
      stage: 'resolved',
      assignee: '张伟',
      elderAck: true,
      guardianNotified: true,
      escalated: true,
      timeline: [
        { id: 't1', time: '16:42', actor: 'elder', text: '老人按下 SOS 按钮', tone: 'danger' },
        { id: 't2', time: '16:42', actor: 'system', text: '已通知主监护人并拨打老人电话', tone: 'danger' },
        { id: 't3', time: '16:44', actor: 'guardian', text: '张伟 已联系老人，确认无碍后关闭告警', tone: 'ok' }
      ]
    }
  ],
  toasts: []
})

export const alertState = state

export const unresolvedAlerts = computed(() =>
  state.alerts.filter((a) => a.status !== 'resolved')
)
export const criticalAlerts = computed(() =>
  unresolvedAlerts.value.filter((a) => a.severity === 'critical')
)
export const resolvedAlerts = computed(() => state.alerts.filter((a) => a.status === 'resolved'))
export const processingAlerts = computed(() => state.alerts.filter((a) => a.status === 'ack'))

export function setRole(role) {
  state.role = role
}

export function selectAlert(id) {
  state.selectedId = id
}

export function dismissToast(id) {
  const index = state.toasts.findIndex((t) => t.id === id)
  if (index > -1) state.toasts.splice(index, 1)
}

function pushEntry(alert, actor, text, tone) {
  alert.timeline.push({ id: uid('entry'), time: clock(), actor, text, tone })
}

function pushToast(payload) {
  const toast = { id: uid('toast'), ...payload }
  state.toasts.push(toast)
  window.setTimeout(() => dismissToast(toast.id), payload.kind === 'critical' ? 15000 : 8000)
}

const deviceTemplates = [
  {
    title: '厨房水浸传感器离线',
    detail: '水浸传感器 30 分钟未上报状态，漏水告警可能失效。',
    source: '水浸传感器 · 厨房',
    icon: 'droplet'
  },
  {
    title: '客厅摄像头离线',
    detail: '设备 20 分钟未上报心跳，实时画面与移动侦测已失效。',
    source: '摄像头 · 客厅',
    icon: 'wifi'
  },
  {
    title: '卧室传感器电量低',
    detail: '设备剩余电量 8%，预计 2 天后关机，需尽快更换电池。',
    source: '人体传感器 · 卧室',
    icon: 'battery'
  },
  {
    title: '大门门磁离线',
    detail: '门磁 10 分钟未上报状态，外出与走失告警可能失效。',
    source: '门磁 · 大门',
    icon: 'wifi'
  }
]

const dangerTemplates = {
  fall: {
    title: '卫生间检测到跌倒',
    detail: '雷达检测到人体倒地 42 秒未起身，已联动摄像头复核。',
    source: '卫生间 · 毫米波雷达',
    icon: 'user'
  },
  arrhythmia: {
    title: '检测到心律不齐',
    detail: '连续 3 分钟不规则心律，心率 118 BPM，超出个人基线。',
    source: '客厅 · 毫米波雷达',
    icon: 'heart'
  },
  sos: {
    title: '老人一键求助',
    detail: '老人端触发 SOS，未选择具体原因，请立即联系。',
    source: '老人端 · 一键求助',
    icon: 'alert'
  }
}

let deviceCursor = 0

/* 触发告警：设备异常走老人端，危险事件直达监护人 */
export function triggerAlert(type) {
  const ts = Date.now()

  if (type === 'device') {
    const tpl = deviceTemplates[deviceCursor % deviceTemplates.length]
    deviceCursor += 1
    const alert = {
      id: `AL-${String(3000 + deviceCursor)}`,
      type: 'device',
      severity: 'warning',
      title: tpl.title,
      detail: tpl.detail,
      source: tpl.source,
      time: clock(ts),
      ts,
      status: 'active',
      stage: 'elder',
      assignee: '',
      elderAck: false,
      guardianNotified: false,
      escalated: false,
      escalateAt: ts + 12 * 1000,
      timeline: [
        {
          id: uid('entry'),
          time: clock(ts),
          actor: 'system',
          text: `检测到设备异常：${tpl.title}`,
          tone: 'warning'
        },
        {
          id: uid('entry'),
          time: clock(ts),
          actor: 'system',
          text: '已推送老人端提醒，等待确认',
          tone: 'info'
        }
      ]
    }
    state.alerts.unshift(alert)
    state.selectedId = alert.id
    pushToast({
      target: 'elder',
      kind: 'warning',
      icon: 'bell',
      title: '设备异常提醒',
      text: `${tpl.title}，请确认设备状态；超时未确认将通知家人。`,
      alertId: alert.id,
      action: 'ack-elder'
    })
    return alert
  }

  const tpl = dangerTemplates[type] || dangerTemplates.sos
  const alert = {
    id: uid('AL').toUpperCase(),
    type,
    severity: 'critical',
    title: tpl.title,
    detail: tpl.detail,
    source: tpl.source,
    time: clock(ts),
    ts,
    status: 'active',
    stage: 'sos',
    assignee: '张伟',
    elderAck: false,
    guardianNotified: true,
    escalated: true,
    timeline: [
      {
        id: uid('entry'),
        time: clock(ts),
        actor: 'system',
        text: `识别到危险事件：${tpl.title}`,
        tone: 'danger'
      },
      {
        id: uid('entry'),
        time: clock(ts),
        actor: 'system',
        text: '已向监护人 张伟 发送 SOS（App 推送 + 电话）',
        tone: 'danger'
      },
      { id: uid('entry'), time: clock(ts), actor: 'system', text: '社区值班已同步', tone: 'info' },
      { id: uid('entry'), time: clock(ts), actor: 'system', text: '老人端已弹出安抚提示', tone: 'info' }
    ]
  }
  state.alerts.unshift(alert)
  state.selectedId = alert.id

  pushToast({
    target: 'guardian',
    kind: 'critical',
    icon: 'alert',
    title: `SOS · ${tpl.title}`,
    text: `${tpl.detail} 已同时拨打主监护人电话。`,
    alertId: alert.id
  })
  pushToast({
    target: 'elder',
    kind: 'info',
    icon: 'shield',
    title: '已通知家人',
    text: '请保持冷静，家人正在联系您。'
  })
  return alert
}

/* 设备异常超时未确认 → 升级监护人 */
export function escalateAlert(id, manual = false) {
  const alert = state.alerts.find((a) => a.id === id)
  if (!alert || alert.status === 'resolved' || alert.escalated) return
  alert.escalated = true
  alert.guardianNotified = true
  alert.stage = 'escalated'
  pushEntry(
    alert,
    'system',
    manual ? '监护人手动升级，已同时通知社区值班' : '老人端超时未确认，已上报监护人 张伟',
    'danger'
  )
  pushToast({
    target: 'guardian',
    kind: 'warning',
    icon: 'bell',
    title: '设备告警已升级',
    text: `${alert.title} · 老人未确认，请及时跟进。`,
    alertId: alert.id
  })
}

/* 老人端确认 */
export function acknowledgeByElder(id) {
  const alert = state.alerts.find((a) => a.id === id)
  if (!alert || alert.status === 'resolved') return
  const isDevice = alert.type === 'device'
  alert.elderAck = true
  alert.guardianNotified = true
  if (alert.status !== 'ack') alert.status = 'ack'
  alert.stage = isDevice ? 'ack' : 'elder-ack'
  pushEntry(
    alert,
    'elder',
    isDevice ? '老人已确认设备状态，稍后自行处理' : '老人表示自己没事，已同步监护人',
    'ok'
  )
  pushToast({
    target: 'guardian',
    kind: 'info',
    icon: 'check',
    title: isDevice ? '老人已确认设备异常' : '老人回应：我没事',
    text: isDevice ? `${alert.title} · 已由老人确认，稍后同步处理结果。` : `${alert.title} · 老人已回应，请电话复核。`,
    alertId: alert.id
  })
}

/* 监护人接单 */
export function acknowledgeByGuardian(id) {
  const alert = state.alerts.find((a) => a.id === id)
  if (!alert || alert.status === 'resolved') return
  alert.status = 'ack'
  alert.stage = 'handling'
  alert.assignee = '张伟'
  alert.guardianNotified = true
  pushEntry(alert, 'guardian', '张伟 已接单，正在联系老人', 'info')
  pushToast({
    target: 'elder',
    kind: 'info',
    icon: 'phone',
    title: '家人已接单',
    text: `${alert.title} · 张伟正在联系您，请保持电话畅通。`
  })
}

/* 处理完成 */
export function resolveAlert(id) {
  const alert = state.alerts.find((a) => a.id === id)
  if (!alert || alert.status === 'resolved') return
  alert.status = 'resolved'
  alert.stage = 'resolved'
  alert.assignee = alert.assignee || '张伟'
  pushEntry(alert, 'guardian', '已处理：确认老人安全，告警关闭', 'ok')
}

/* 设备异常超时检查（12 秒） */
window.setInterval(() => {
  const t = Date.now()
  state.alerts.forEach((alert) => {
    if (
      alert.type === 'device' &&
      alert.status === 'active' &&
      !alert.escalated &&
      alert.escalateAt &&
      t >= alert.escalateAt
    ) {
      escalateAlert(alert.id)
    }
  })
}, 1000)
