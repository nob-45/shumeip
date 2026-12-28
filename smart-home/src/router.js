import { createRouter, createWebHashHistory } from 'vue-router'
import CameraView from './views/CameraView.vue'
import SensorView from './views/SensorView.vue'
import ChatView from './views/ChatView.vue'
import AlertView from './views/AlertView.vue'

const env = import.meta.env || {}
const BASE_PATH = env.BASE_URL || '/'

/* 页面显示名：底部 TabBar 直接读取 meta.label */
const routes = [
  { path: '/', redirect: '/camera' },
  {
    path: '/camera',
    name: 'camera',
    component: CameraView,
    meta: {
      label: '摄像头',
      subtitle: 'Living Room',
      glyph: 'camera'
    }
  },
  {
    path: '/sensors',
    name: 'sensors',
    component: SensorView,
    meta: {
      label: '传感器',
      subtitle: 'Environment',
      glyph: 'sensor'
    }
  },
  {
    path: '/chat',
    name: 'chat',
    component: ChatView,
    meta: {
      label: 'AI 对话',
      subtitle: 'Assistant',
      glyph: 'chat'
    }
  },
  {
    path: '/alerts',
    name: 'alerts',
    component: AlertView,
    meta: {
      label: '告警',
      subtitle: 'Alerts',
      glyph: 'bell'
    }
  }
]

export const navRoutes = routes.filter((r) => r.meta)
export { BASE_PATH }

export default createRouter({
  history: createWebHashHistory(BASE_PATH),
  routes
})
