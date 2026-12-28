<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import PanelCard from '../components/PanelCard.vue'
import {
  acknowledgeByElder,
  acknowledgeByGuardian,
  alertRules,
  alertState,
  criticalAlerts,
  escalateAlert,
  guardians,
  resolveAlert,
  resolvedAlerts,
  selectAlert,
  setRole,
  triggerAlert,
  typeMeta,
  unresolvedAlerts
} from '../alerts'

const isGuardian = computed(() => alertState.role === 'guardian')
const roleLabel = computed(() => (isGuardian.value ? '监护人端' : '老人端'))

const filter = ref('all')
const filters = computed(() => [
  { key: 'all', label: '全部', count: alertState.alerts.length },
  { key: 'critical', label: '紧急', count: criticalAlerts.value.length },
  {
    key: 'device',
    label: '设备',
    count: alertState.alerts.filter((a) => a.type === 'device').length
  },
  { key: 'resolved', label: '已处理', count: resolvedAlerts.value.length }
])

const rank = (a) =>
  (a.status === 'resolved' ? 2 : a.severity === 'critical' ? 0 : 1) * 10 +
  (a.status === 'ack' ? 1 : 0)

const visibleAlerts = computed(() => {
  const list = alertState.alerts.filter((a) => {
    if (filter.value === 'critical') return a.severity === 'critical' && a.status !== 'resolved'
    if (filter.value === 'device') return a.type === 'device'
    if (filter.value === 'resolved') return a.status === 'resolved'
    if (!isGuardian.value) return a.status !== 'resolved'
    return true
  })
  return [...list].sort((a, b) => rank(a) - rank(b) || b.ts - a.ts)
})

const selected = computed(
  () => alertState.alerts.find((a) => a.id === alertState.selectedId) || visibleAlerts.value[0]
)

const now = ref(Date.now())
let ticker = null

onMounted(() => {
  ticker = window.setInterval(() => {
    now.value = Date.now()
  }, 1000)
})

onBeforeUnmount(() => window.clearInterval(ticker))

function remaining(alert) {
  if (!alert?.escalateAt) return 0
  return Math.max(0, Math.ceil((alert.escalateAt - now.value) / 1000))
}

function statusLabel(alert) {
  if (alert.status === 'resolved') return '已处理'
  if (alert.status === 'ack') return alert.type === 'device' ? '老人已确认' : '处理中'
  if (alert.type === 'device') return alert.escalated ? '已升级' : '待老人确认'
  return 'SOS 已送达'
}

function statusTone(alert) {
  if (alert.status === 'resolved') return 'ok'
  if (alert.status === 'ack') return 'info'
  return alert.severity === 'critical' ? 'danger' : 'warn'
}

function routeText(alert) {
  if (alert.status === 'resolved') return '已归档 · 处理完成'
  if (alert.type === 'device') {
    if (alert.escalated) return '已升级至监护人 张伟 + 社区'
    if (alert.status === 'ack') return '老人已确认 · 已同步监护人'
    return `老人端已提醒 · ${remaining(alert)} 秒后升级监护人`
  }
  if (alert.status === 'ack') return '监护人已接单 · 正在联系老人'
  return 'SOS 已直达监护人 张伟 + 社区'
}

const actorLabel = (actor) =>
  ({ system: '系统', guardian: '监护人', elder: '老人端' })[actor] || actor

const primary = computed(() => {
  const alert = selected.value
  if (!alert || alert.status === 'resolved') return null
  if (isGuardian.value) {
    if (alert.type === 'device' && alert.status === 'active' && !alert.escalated) {
      return { label: '立即升级', run: 'escalate', tone: 'warn' }
    }
    if (alert.status === 'active') return { label: '接单处理', run: 'ack', tone: 'primary' }
    return { label: '标记已处理', run: 'resolve', tone: 'primary' }
  }
  if (alert.status === 'active') {
    return {
      label: alert.type === 'device' ? '我知道了' : '我没事',
      run: 'elder-ack',
      tone: 'primary'
    }
  }
  return null
})

function runPrimary() {
  const alert = selected.value
  if (!alert || !primary.value) return
  if (primary.value.run === 'escalate') escalateAlert(alert.id, true)
  else if (primary.value.run === 'ack') acknowledgeByGuardian(alert.id)
  else if (primary.value.run === 'resolve') resolveAlert(alert.id)
  else if (primary.value.run === 'elder-ack') acknowledgeByElder(alert.id)
}

function handleResolve() {
  if (selected.value) resolveAlert(selected.value.id)
}

const tagTone = {
  danger: 'bg-rose-100 text-rose-600',
  warn: 'bg-amber-100 text-amber-600',
  info: 'bg-sky-100 text-sky-600',
  ok: 'bg-emerald-50 text-emerald-600'
}

const iconTone = {
  danger: 'bg-rose-50 text-rose-500',
  warn: 'bg-amber-50 text-amber-500',
  info: 'bg-sky-50 text-sky-600',
  ok: 'bg-emerald-50 text-emerald-600'
}
</script>

<template>
  <div class="page-grid alert-page">
    <!-- 左：概览、规则、告警自检 / 求助 -->
    <div class="col-stack">
      <PanelCard title="告警概览" subtitle="实时监控" icon="bell" tone="rose">
        <div class="grid grid-cols-3 gap-2">
          <div class="relative overflow-hidden rounded-xl bg-rose-50/50 px-3 py-2">
            <span class="absolute inset-y-2 left-1.5 w-[3px] rounded-full bg-rose-200"></span>
            <p class="pl-2 text-[10.5px] text-slate-500">未完成</p>
            <p class="num mt-0.5 pl-2 text-2xl text-slate-800">{{ unresolvedAlerts.length }}</p>
          </div>
          <div class="relative overflow-hidden rounded-xl bg-rose-50/50 px-3 py-2">
            <span class="absolute inset-y-2 left-1.5 w-[3px] rounded-full bg-rose-400"></span>
            <p class="pl-2 text-[10.5px] text-slate-500">紧急</p>
            <p class="num mt-0.5 pl-2 text-2xl text-rose-600">{{ criticalAlerts.length }}</p>
          </div>
          <div class="relative overflow-hidden rounded-xl bg-rose-50/50 px-3 py-2">
            <span class="absolute inset-y-2 left-1.5 w-[3px] rounded-full bg-emerald-300"></span>
            <p class="pl-2 text-[10.5px] text-slate-500">已处理</p>
            <p class="num mt-0.5 pl-2 text-2xl text-emerald-600">{{ resolvedAlerts.length }}</p>
          </div>
        </div>

        <div class="mt-2.5 flex items-center gap-1.5 text-[11.5px] text-slate-500">
          <span class="h-1.5 w-1.5 rounded-full bg-emerald-500"></span>
          当前值班 <strong class="font-medium text-slate-800">{{ isGuardian ? '张伟（主监护人）' : '社区 + 家属' }}</strong>
        </div>
        <p class="mt-1.5 text-[11px] leading-relaxed text-slate-400">
          紧急事件平均响应 38 秒，超时自动转社区值班。
        </p>
      </PanelCard>

      <PanelCard title="通知规则" subtitle="按事件类型分流" icon="shield" tone="amber">
        <div class="flex flex-col gap-2">
          <div
            v-for="rule in alertRules"
            :key="rule.key"
            class="rounded-xl border p-2.5"
            :class="rule.tone === 'danger' ? 'border-rose-100 bg-rose-50/30' : 'border-amber-100 bg-amber-50/30'"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-[12.5px] font-semibold text-slate-800">{{ rule.title }}</span>
              <span
                class="rounded-full px-2 py-0.5 text-[9.5px] font-bold"
                :class="rule.tone === 'danger' ? 'bg-rose-100 text-rose-600' : 'bg-amber-100 text-amber-700'"
              >
                {{ rule.tag }}
              </span>
            </div>
            <div class="mt-1.5 flex flex-wrap gap-1">
              <span
                v-for="(step, index) in rule.steps"
                :key="step"
                class="inline-flex items-center gap-1 rounded-full border border-white bg-white/80 py-0.5 pl-0.5 pr-1.5 text-[9.5px] text-slate-500"
              >
                <i
                  class="grid h-3 w-3 place-items-center rounded-full font-mono text-[8px] font-bold not-italic"
                  :class="rule.tone === 'danger' ? 'bg-rose-50 text-rose-500' : 'bg-amber-50 text-amber-600'"
                >
                  {{ index + 1 }}
                </i>
                {{ step }}
              </span>
            </div>
            <p class="mt-1 text-[10px] text-slate-400">{{ rule.note }}</p>
          </div>
        </div>
      </PanelCard>

      <PanelCard v-if="isGuardian" title="告警自检" subtitle="验证通知通道" icon="play" tone="gray">
        <div class="grid grid-cols-2 gap-2">
          <button
            class="inline-flex h-8 items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-white text-[11.5px] font-medium text-slate-600 transition-all duration-200 hover:border-sky-200 hover:bg-sky-50 hover:text-sky-600"
            type="button"
            @click="triggerAlert('device')"
          >
            <AppIcon name="wifi" :size="14" />设备异常
          </button>
          <button
            class="inline-flex h-8 items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-white text-[11.5px] font-medium text-slate-600 transition-all duration-200 hover:border-sky-200 hover:bg-sky-50 hover:text-sky-600"
            type="button"
            @click="triggerAlert('fall')"
          >
            <AppIcon name="user" :size="14" />老人跌倒
          </button>
          <button
            class="inline-flex h-8 items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-white text-[11.5px] font-medium text-slate-600 transition-all duration-200 hover:border-sky-200 hover:bg-sky-50 hover:text-sky-600"
            type="button"
            @click="triggerAlert('arrhythmia')"
          >
            <AppIcon name="heart" :size="14" />心率不齐
          </button>
          <button
            class="inline-flex h-8 items-center justify-center gap-1.5 rounded-xl border border-rose-200 bg-rose-50 text-[11.5px] font-medium text-rose-600 transition-all duration-200 hover:bg-rose-100"
            type="button"
            @click="triggerAlert('sos')"
          >
            <AppIcon name="alert" :size="14" />一键 SOS
          </button>
        </div>
        <p class="mt-1.5 text-[10.5px] text-slate-400">设备异常会同时通知老人与监护人。</p>
      </PanelCard>

      <PanelCard v-else title="一键求助" subtitle="立即通知家人" icon="phone" tone="rose">
        <button
          class="flex w-full items-center gap-3 rounded-xl bg-gradient-to-r from-rose-500 to-rose-600 p-3.5 text-left text-white shadow-[0_12px_26px_-12px_rgba(225,29,72,0.65)] transition-transform duration-200 hover:-translate-y-0.5"
          type="button"
          @click="triggerAlert('sos')"
        >
          <span class="grid h-10 w-10 place-items-center rounded-xl bg-white/20">
            <AppIcon name="phone" :size="20" />
          </span>
          <span class="flex flex-col">
            <strong class="text-[15px] font-semibold">呼叫家人</strong>
            <span class="text-[11px] text-white/80">同时通知主监护人与社区</span>
          </span>
        </button>
        <p class="mt-2 text-[10.5px] text-slate-400">按下后立即进入 SOS 流程，无需等待确认。</p>
      </PanelCard>
    </div>

    <!-- 中：告警列表 -->
    <section class="surface flex min-h-0 flex-col overflow-hidden">
      <header class="flex flex-none flex-wrap items-center justify-between gap-3 border-b border-slate-100 px-5 py-4">
        <div>
          <h1 class="text-[16px] font-semibold tracking-tight text-slate-900">
            {{ isGuardian ? '告警中心' : '我的提醒' }}
          </h1>
          <p class="mt-1 text-[11.5px] text-slate-400">
            {{
              isGuardian
                ? '危险事件直达监护人，设备异常先由老人确认'
                : '设备异常先提醒您，危险情况会直接通知家人'
            }}
          </p>
        </div>
        <div class="flex flex-none items-center gap-1 rounded-full bg-slate-100 p-1">
          <button
            class="rounded-full px-3 py-1 text-[11px] font-medium transition-all duration-200"
            :class="isGuardian ? 'bg-white text-sky-600 shadow-sm' : 'text-slate-500 hover:text-slate-700'"
            type="button"
            @click="setRole('guardian')"
          >
            监护人端
          </button>
          <button
            class="rounded-full px-3 py-1 text-[11px] font-medium transition-all duration-200"
            :class="!isGuardian ? 'bg-white text-sky-600 shadow-sm' : 'text-slate-500 hover:text-slate-700'"
            type="button"
            @click="setRole('elder')"
          >
            老人端
          </button>
        </div>
      </header>

      <div class="flex flex-none items-center gap-1.5 border-b border-slate-100 bg-slate-50/40 px-5 py-2.5">
        <button
          v-for="item in filters"
          :key="item.key"
          class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-medium transition-all duration-200"
          :class="filter === item.key ? 'bg-white text-sky-600 shadow-sm ring-1 ring-slate-200/60' : 'text-slate-500 hover:bg-white/70'"
          type="button"
          @click="filter = item.key"
        >
          {{ item.label }}
          <span class="font-mono text-[10px] tabular-nums" :class="filter === item.key ? 'text-sky-500' : 'text-slate-400'">{{ item.count }}</span>
        </button>
        <span class="ml-auto inline-flex items-center gap-1.5 rounded-full bg-emerald-50 px-2.5 py-1 text-[10.5px] font-semibold text-emerald-600">
          <span class="h-1.5 w-1.5 rounded-full bg-emerald-500"></span>{{ roleLabel }}在线
        </span>
      </div>

      <div class="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto bg-white p-3">
        <button
          v-for="alert in visibleAlerts"
          :key="alert.id"
          class="group flex w-full items-start gap-3 rounded-xl border px-3 py-3 text-left transition-all duration-200"
          :class="
            selected && alert.id === selected.id
              ? 'border-sky-200 bg-sky-50/50'
              : 'border-transparent hover:bg-slate-50'
          "
          type="button"
          @click="selectAlert(alert.id)"
        >
          <span class="grid h-8 w-8 flex-none place-items-center rounded-lg" :class="iconTone[statusTone(alert)]">
            <AppIcon :name="typeMeta[alert.type].icon" :size="16" />
          </span>

          <span class="flex min-w-0 flex-1 flex-col gap-1">
            <span class="flex items-center justify-between gap-2">
              <span class="truncate text-[13px] font-semibold text-slate-800">{{ alert.title }}</span>
              <span class="flex-none rounded-md px-1.5 py-0.5 text-[10px] font-bold" :class="tagTone[statusTone(alert)]">
                {{ statusLabel(alert) }}
              </span>
            </span>
            <span class="truncate text-[10.5px] text-slate-400">
              {{ typeMeta[alert.type].label }} · {{ alert.source }} · {{ alert.time }}
            </span>
            <span
              class="text-[10.5px]"
              :class="alert.severity === 'critical' && alert.status !== 'resolved' ? 'font-medium text-rose-500' : 'text-slate-500'"
            >
              {{ routeText(alert) }}
            </span>
          </span>
        </button>

        <p v-if="!visibleAlerts.length" class="m-auto flex items-center gap-2 py-8 text-[12.5px] text-slate-400">
          <AppIcon name="check" :size="18" />
          当前筛选下没有告警
        </p>
      </div>
    </section>

    <!-- 右：详情与联系人 -->
    <div class="col-stack">
      <PanelCard title="告警详情" :subtitle="selected ? selected.id : '—'" icon="alert" tone="blue">
        <div v-if="selected">
          <div class="flex items-center justify-between gap-2">
            <span class="rounded-md px-1.5 py-0.5 text-[10px] font-bold" :class="tagTone[statusTone(selected)]">
              {{ statusLabel(selected) }}
            </span>
            <span class="font-mono text-[10.5px] tabular-nums text-slate-400">{{ selected.time }}</span>
          </div>

          <h2 class="mt-2 text-[15.5px] font-semibold tracking-tight text-slate-900">{{ selected.title }}</h2>
          <p class="mt-1 text-[11.5px] leading-relaxed text-slate-500">{{ selected.detail }}</p>

          <div class="mt-2 flex flex-wrap gap-3 text-[10.5px] text-slate-400">
            <span class="inline-flex items-center gap-1"><AppIcon name="camera" :size="12" />{{ selected.source }}</span>
            <span class="inline-flex items-center gap-1"><AppIcon name="user" :size="12" />{{ selected.assignee || '待接单' }}</span>
          </div>

          <div class="mt-3 flex gap-2">
            <button
              v-if="primary"
              class="h-8 rounded-lg px-3.5 text-[11.5px] font-semibold text-white shadow-sm transition hover:-translate-y-0.5"
              :class="primary.tone === 'warn' ? 'bg-amber-500 hover:bg-amber-600' : 'bg-sky-500 hover:bg-sky-600'"
              type="button"
              @click="runPrimary"
            >
              {{ primary.label }}
            </button>
            <button
              v-if="isGuardian && selected.status !== 'resolved' && primary && primary.run !== 'resolve'"
              class="h-8 rounded-lg border border-slate-200 bg-white px-3 text-[11.5px] font-medium text-slate-600 transition hover:bg-slate-50"
              type="button"
              @click="handleResolve"
            >
              标记已处理
            </button>
          </div>

          <ol class="mt-2.5 max-h-44 overflow-y-auto border-t border-slate-100 pt-2.5">
            <li
              v-for="entry in selected.timeline"
              :key="entry.id"
              class="relative flex gap-2.5 pb-2.5 last:pb-0"
            >
              <span class="relative flex flex-none flex-col items-center">
                <span
                  class="mt-1 h-2 w-2 rounded-full ring-2 ring-white"
                  :class="entry.tone === 'danger' ? 'bg-rose-500' : entry.tone === 'ok' ? 'bg-emerald-500' : entry.tone === 'warning' ? 'bg-amber-500' : 'bg-slate-300'"
                ></span>
                <span v-if="entry !== selected.timeline[selected.timeline.length - 1]" class="absolute top-3.5 h-full w-px bg-slate-200"></span>
              </span>
              <div class="min-w-0">
                <p class="text-[11px] leading-relaxed text-slate-600">{{ entry.text }}</p>
                <p class="mt-0.5 font-mono text-[9.5px] tabular-nums text-slate-400">
                  {{ entry.time }} · {{ actorLabel(entry.actor) }}
                </p>
              </div>
            </li>
          </ol>
        </div>
      </PanelCard>

      <PanelCard title="通知对象" subtitle="按顺序呼叫" icon="phone" tone="mint">
        <ul class="flex flex-col">
          <li
            v-for="person in guardians"
            :key="person.id"
            class="flex items-center gap-2.5 border-b border-slate-100 py-2.5 last:border-b-0"
          >
            <span
              class="grid h-8 w-8 flex-none place-items-center rounded-lg text-[12px] font-semibold"
              :class="person.primary ? 'bg-emerald-50 text-emerald-600' : 'bg-slate-100 text-slate-500'"
            >
              {{ person.name.slice(0, 1) }}
            </span>
            <div class="min-w-0 flex-1">
              <p class="text-[12.5px] font-medium text-slate-800">
                {{ person.name }}
                <span class="ml-1 text-[10px] font-normal text-slate-400">{{ person.relation }}</span>
              </p>
              <p class="mt-0.5 truncate font-mono text-[10px] text-slate-400">{{ person.phone }} · {{ person.channels.join(' / ') }}</p>
            </div>
            <span
              class="flex-none rounded-full px-2 py-0.5 text-[9.5px] font-semibold"
              :class="person.online ? 'bg-emerald-50 text-emerald-600' : 'bg-slate-100 text-slate-400'"
            >
              {{ person.online ? '在线' : '离线' }}
            </span>
          </li>
        </ul>
        <p class="mt-1.5 text-[10.5px] leading-relaxed text-slate-400">
          紧急告警会同时拨打主监护人电话，无人接听时转社区值班。
        </p>
      </PanelCard>
    </div>
  </div>
</template>

<style scoped>
.alert-page {
  overflow: hidden;
}
</style>
