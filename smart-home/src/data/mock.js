/* 本地演示数据：全部为前端模拟，暂不接入云端 / 后端 */

export const deviceInfo = {
  room: '客厅',
  name: 'Tmart Home',
  firmware: 'v2.4.1',
  model: 'SH-Hub Mini',
  storageUsed: 86,
  storageTotal: 100
}

export const temperatureSeries = {
  unit: '°C',
  now: 20,
  min: 0,
  max: 70,
  labels: ['08', '10', '12', '14', '16', '18', '20'],
  values: [0, 19, 15, 42, 39, 47, 53]
}

export const cameraInfo = {
  name: '客厅 · 主摄像头',
  location: 'Living Room',
  resolution: '2K',
  fps: 25,
  latency: '128ms',
  network: 'RFC',
  codec: 'H.265'
}

export const cameraEvents = [
  {
    id: 1,
    type: 'alert',
    title: '检测到移动',
    detail: '沙发区域 · 人形识别',
    time: '21:04',
    tone: 'danger'
  },
  {
    id: 2,
    type: 'info',
    title: '夜间模式已开启',
    detail: '红外补光 · 自动',
    time: '20:12',
    tone: 'info'
  },
  {
    id: 3,
    type: 'check',
    title: '录像已上传',
    detail: '本地存储 · 128 MB',
    time: '19:48',
    tone: 'ok'
  },
  {
    id: 4,
    type: 'info',
    title: '画面恢复正常',
    detail: '网络抖动已恢复',
    time: '18:30',
    tone: 'info'
  }
]

export const sensorList = [
  {
    id: 'temp',
    name: '温度',
    value: '23.4',
    unit: '°C',
    icon: 'thermometer',
    tone: 'brand',
    trend: '+0.6',
    hint: '舒适区间 20–26°C',
    percent: 58
  },
  {
    id: 'hum',
    name: '湿度',
    value: '47',
    unit: '%',
    icon: 'droplet',
    tone: 'info',
    trend: '-2',
    hint: '舒适区间 40–60%',
    percent: 47
  },
  {
    id: 'air',
    name: '空气质量',
    value: '32',
    unit: 'AQI',
    icon: 'leaf',
    tone: 'ok',
    trend: '优',
    hint: 'PM2.5 12 μg/m³',
    percent: 78
  }
]

export const hourlyHumidity = {
  labels: ['08', '10', '12', '14', '16', '18', '20'],
  values: [41, 45, 52, 49, 46, 44, 47]
}

/* Tmart Home 可切换曲线：温度 / 湿度 / 空气质量 */
export const sensorSeries = {
  temp: {
    labels: ['08', '10', '12', '14', '16', '18', '20'],
    values: [21.6, 22.3, 22.9, 24.1, 23.7, 22.8, 23.4],
    min: 18,
    max: 28,
    ticks: 5,
    unit: '°C'
  },
  hum: {
    labels: ['08', '10', '12', '14', '16', '18', '20'],
    values: [41, 45, 52, 49, 46, 44, 47],
    min: 30,
    max: 60,
    ticks: 3,
    unit: '%'
  },
  air: {
    labels: ['08', '10', '12', '14', '16', '18', '20'],
    values: [48, 44, 39, 36, 34, 30, 32],
    min: 0,
    max: 60,
    ticks: 3,
    unit: 'AQI'
  }
}

/* 心率监测：毫米波雷达 / 智能手表融合的模拟数据（非医疗级，仅参考） */
export const heartRate = {
  bpm: 72,
  resting: 64,
  avg: 71,
  min: 58,
  max: 96,
  status: '正常',
  updated: '刚刚',
  source: '毫米波雷达'
}

/* 人体存在检测：雷达 + PIR 融合（只保留状态类信息） */
export const presence = {
  detected: true,
  distance: 2.4,
  zone: '客厅 · 沙发区域',
  duration: '12 分钟',
  lastActive: '18 秒前',
  sensor: '毫米波雷达 + PIR'
}

export const sensorAlerts = [
  { id: 1, icon: 'alert', title: '客厅温度偏高', detail: '超过设定阈值 26°C', time: '13:24', tone: 'danger' },
  { id: 2, icon: 'droplet', title: '湿度低于阈值', detail: '当前 47% · 建议加湿', time: '12:10', tone: 'info' },
  { id: 3, icon: 'check', title: '空气净化完成', detail: 'AQI 由 48 降至 32', time: '11:40', tone: 'ok' },
  { id: 4, icon: 'radar', title: '检测到人体停留', detail: '沙发区域 · 持续 12 分钟', time: '10:05', tone: 'warn' }
]

export const assistant = {
  name: '康康',
  role: '家庭 AI 助手',
  avatar:
    'data:image/svg+xml;utf8,' +
    encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
      <defs>
        <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0f172a"/><stop offset="1" stop-color="#1e293b"/></linearGradient>
        <linearGradient id="visor" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#38bdf8"/><stop offset="1" stop-color="#818cf8"/></linearGradient>
      </defs>
      <rect width="64" height="64" rx="17" fill="url(#bg)"/>
      <circle cx="32" cy="34" r="21" fill="none" stroke="#38bdf8" stroke-opacity="0.16"/>
      <path d="M32 13v6" stroke="#94a3b8" stroke-width="2" stroke-linecap="round"/>
      <circle cx="32" cy="11.5" r="2.6" fill="#38bdf8"/>
      <rect x="15" y="22" width="34" height="25" rx="9.5" fill="#e2e8f0"/>
      <rect x="19.5" y="26.5" width="25" height="13" rx="6" fill="#0b1220"/>
      <circle cx="27" cy="33" r="2.5" fill="#38bdf8"/>
      <circle cx="37" cy="33" r="2.5" fill="#818cf8"/>
      <path d="M27.5 36.5h9" stroke="#1e293b" stroke-width="1" stroke-opacity="0.5"/>
      <path d="M25 41.5c2.2 1.8 4.6 2.7 7 2.7s4.8-.9 7-2.7" stroke="#94a3b8" stroke-width="1.8" fill="none" stroke-linecap="round"/>
      <rect x="11.5" y="29" width="3" height="10" rx="1.5" fill="#64748b"/>
      <rect x="49.5" y="29" width="3" height="10" rx="1.5" fill="#64748b"/>
      <path d="M22 51h20" stroke="#38bdf8" stroke-opacity="0.3" stroke-width="1.2"/>
      <circle cx="46" cy="17" r="1.6" fill="#22d3ee"/>
      <circle cx="18" cy="18" r="1.2" fill="#818cf8" opacity="0.8"/>
    </svg>`)
}

export const chatThread = [
  {
    id: 1,
    from: 'assistant',
    kind: 'text',
    time: '20:02',
    text: '晚上好，客厅的夜间模式已经启动，需要我做点什么吗？'
  },
  {
    id: 2,
    from: 'user',
    kind: 'text',
    time: '20:03',
    text: '帮我看看客厅现在的温度，顺便把灯光调暗一点。'
  },
  {
    id: 3,
    from: 'assistant',
    kind: 'text',
    time: '20:03',
    text: '客厅当前 23.4°C，湿度 47%，空气挺好。已经把主灯调到 35%，氛围灯保持暖光。'
  },
  {
    id: 4,
    from: 'user',
    kind: 'voice',
    time: '20:05',
    duration: '0:06',
    text: '如果有人靠近门口，记得提醒我。'
  },
  {
    id: 5,
    from: 'assistant',
    kind: 'card',
    time: '20:06',
    text: '已开启门口人形侦测提醒，触发后会通过摄像头页面推送。',
    card: {
      icon: 'shield',
      title: '门口侦测 · 已开启',
      meta: '摄像头页面 · 实时推送',
      action: '查看摄像头'
    }
  },
  {
    id: 6,
    from: 'user',
    kind: 'text',
    time: '20:08',
    text: '今天家里用电多少？'
  },
  {
    id: 7,
    from: 'assistant',
    kind: 'stat',
    time: '20:08',
    text: '今天累计用电 6.2 kWh，比昨天少 8%，主要来自空调和热水器。',
    stats: [
      { label: '空调', value: '3.1 kWh' },
      { label: '热水器', value: '1.8 kWh' },
      { label: '其他', value: '1.3 kWh' }
    ]
  }
]

/* 会话记录：只读的历史对话，不包含发送 / 语音录制等聊天功能 */
export const chatSessions = [
  {
    id: 1,
    title: '客厅温湿度与灯光',
    date: '今天',
    time: '20:08',
    messages: chatThread
  },
  {
    id: 2,
    title: '门口侦测提醒设置',
    date: '今天',
    time: '19:42',
    messages: [
      {
        id: 11,
        from: 'user',
        kind: 'text',
        time: '19:40',
        text: '如果有人靠近门口，记得提醒我。'
      },
      {
        id: 12,
        from: 'assistant',
        kind: 'card',
        time: '19:41',
        text: '已开启门口人形侦测提醒，触发后会通过摄像头页面推送。',
        card: {
          icon: 'shield',
          title: '门口侦测 · 已开启',
          meta: '摄像头页面 · 实时推送',
          action: '查看摄像头'
        }
      },
      {
        id: 13,
        from: 'user',
        kind: 'voice',
        time: '19:42',
        duration: '0:05',
        text: '顺便把提醒声音调小一点。'
      },
      {
        id: 14,
        from: 'assistant',
        kind: 'text',
        time: '19:42',
        text: '好的，提醒音量已调到 30%，仅保留关键事件提示。'
      }
    ]
  },
  {
    id: 3,
    title: '今日用电统计',
    date: '昨天',
    time: '18:20',
    messages: [
      {
        id: 21,
        from: 'user',
        kind: 'text',
        time: '18:18',
        text: '今天家里用电多少？'
      },
      {
        id: 22,
        from: 'assistant',
        kind: 'stat',
        time: '18:19',
        text: '今天累计用电 6.2 kWh，比昨天少 8%，主要来自空调和热水器。',
        stats: [
          { label: '空调', value: '3.1 kWh' },
          { label: '热水器', value: '1.8 kWh' },
          { label: '其他', value: '1.3 kWh' }
        ]
      },
      {
        id: 23,
        from: 'user',
        kind: 'text',
        time: '18:20',
        text: '和上周比呢？'
      },
      {
        id: 24,
        from: 'assistant',
        kind: 'text',
        time: '18:20',
        text: '比上周同期少 5%，主要是空调使用时长减少了 1.4 小时。'
      }
    ]
  },
  {
    id: 4,
    title: '周末回家场景',
    date: '昨天',
    time: '09:15',
    messages: [
      {
        id: 31,
        from: 'user',
        kind: 'text',
        time: '09:12',
        text: '帮我准备周末回家的场景。'
      },
      {
        id: 32,
        from: 'assistant',
        kind: 'text',
        time: '09:13',
        text: '已生成「回家模式」，包含客厅灯、空调与热水器，可在到达前 20 分钟触发。'
      },
      {
        id: 33,
        from: 'assistant',
        kind: 'card',
        time: '09:15',
        text: '场景已保存到「我的场景」。',
        card: {
          icon: 'grid',
          title: '回家模式 · 待启用',
          meta: '3 个设备 · 一键执行',
          action: '查看摄像头'
        }
      }
    ]
  },
  {
    id: 5,
    title: '空气净化器联动',
    date: '10-27',
    time: '14:30',
    messages: [
      {
        id: 41,
        from: 'user',
        kind: 'text',
        time: '14:26',
        text: '空气净化器最近怎么样？'
      },
      {
        id: 42,
        from: 'assistant',
        kind: 'text',
        time: '14:27',
        text: '过去 24 小时运行 9 小时，AQI 平均 34，滤芯剩余 62%。'
      },
      {
        id: 43,
        from: 'user',
        kind: 'voice',
        time: '14:29',
        duration: '0:04',
        text: '滤芯大概什么时候需要换？'
      },
      {
        id: 44,
        from: 'assistant',
        kind: 'text',
        time: '14:30',
        text: '按当前使用强度，预计 46 天后需要更换，到时我会提前提醒你。'
      }
    ]
  }
]

/* 记录信息（只读） */
export const chatOverview = {
  sessions: chatSessions.length,
  messages: chatSessions.reduce((n, s) => n + s.messages.length, 0),
  voice: chatSessions.reduce(
    (n, s) => n + s.messages.filter((m) => m.kind === 'voice').length,
    0
  ),
  lastAt: '今天 20:08',
  savedAt: '20:09',
  retention: '30 天'
}
