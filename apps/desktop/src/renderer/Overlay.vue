<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import type { AnswerEvent, TranscriptEvent } from '../shared/bridge'
import type { CoreStatus } from '../shared/status'
import type { AnswerStyleKey, OverlayCommand, OverlaySettings } from '../shared/overlay'
import {
  ANSWER_STYLES,
  FONT_SCALE_MAX,
  FONT_SCALE_MIN,
  OPACITY_MAX,
  OPACITY_MIN,
  answerStyleLabel,
} from '../shared/overlay'
import { AnswerLatencyTracker } from './services/answer-latency'
import { OverlayState, type OverlayView } from './services/overlay-state'
import { StatusPoller } from './services/status-poller'

const state = new OverlayState()
const view = ref<OverlayView>(state.snapshot())
const settings = ref<OverlaySettings | null>(null)
const error = ref<string | null>(null)
const unsubscribers: (() => void)[] = []
let statusPoller: StatusPoller | undefined

const QUESTION_TYPE_LABELS: Record<string, string> = {
  technical: '技术',
  project: '项目',
  behavioral: '行为 / HR',
  scenario: '情景 / 设计',
  follow_up: '追问',
  general: '通用',
}

const ANSWER_STATE_LABELS: Record<string, string> = {
  idle: '等待',
  running: '生成中',
  completed: '已完成',
  cancelled: '已取消',
  failed: '失败',
}

const RISK_LABELS: Record<string, string> = {
  safe: '已核对',
  reviewing: '需核实',
  unsupported: '证据不足',
  failed: '失败',
}

const RISK_TONES: Record<string, string> = {
  safe: 'ok',
  reviewing: 'warn',
  unsupported: 'bad',
  failed: 'bad',
}

let syncFrame: number | null = null

function sync(): void {
  view.value = state.snapshot()
}

/** V2.1.1：流式事件按动画帧合并刷新，避免每个字符/chunk 都触发一次高成本重渲染。 */
function scheduleSync(): void {
  if (syncFrame !== null) return
  if (typeof requestAnimationFrame !== 'function') {
    sync()
    return
  }
  syncFrame = requestAnimationFrame(() => {
    syncFrame = null
    sync()
  })
}

/** V2.1.2：确认首段答案已写入可见 DOM（窗口可见、内容匹配、尺寸/样式可见）。 */
function isAnswerDomVisible(requestId: string, firstDelta: string): boolean {
  if (settings.value && !settings.value.visible) return false
  if (typeof document !== 'undefined' && (document.visibilityState === 'hidden' || document.hidden)) {
    return false
  }
  const current = view.value.current
  if (!current || current.requestId !== requestId || current.revoked) return false
  if (typeof document === 'undefined') return false
  const element = document.querySelector('.answer-text')
  if (!element) return false
  const text = element.textContent ?? ''
  if (!text.includes(firstDelta)) return false
  if (typeof element.getBoundingClientRect === 'function') {
    const rect = element.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return false
  }
  if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
    const style = window.getComputedStyle(element)
    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) {
      return false
    }
  }
  return true
}

/** T7：等待 Vue nextTick 与渲染帧后确认 DOM 实际可见，再记录显示时间。 */
function scheduleDisplayCheck(
  requestId: string,
  firstDelta: string,
  done: (visible: boolean) => void,
): () => void {
  let cancelled = false
  let frameId: number | null = null
  const check = (): void => {
    if (cancelled) return
    if (typeof requestAnimationFrame === 'function') {
      frameId = requestAnimationFrame(() => {
        frameId = null
        if (cancelled) return
        done(isAnswerDomVisible(requestId, firstDelta))
      })
    } else {
      done(isAnswerDomVisible(requestId, firstDelta))
    }
  }
  void nextTick().then(check, check)
  return () => {
    cancelled = true
    if (frameId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(frameId)
    }
    frameId = null
  }
}

const latencyTracker = new AnswerLatencyTracker({
  now: () => Date.now(),
  scheduleDisplayCheck,
  report: (report) => {
    void window.copilot.reportAnswerLatency(report).catch(() => undefined)
  },
})

function describe(cause: unknown): string {
  return cause instanceof Error ? cause.message : String(cause)
}

function applySettings(next: OverlaySettings): void {
  settings.value = next
  state.setStyle(next.answerStyle)
  state.setContentProtection(next.contentProtection)
  sync()
}

const statusText = computed(() => {
  if (!view.value.coreConnected) return 'Core 未连接'
  if (view.value.capturing) return '正在聆听'
  return '已暂停采集'
})

const statusTone = computed(() => {
  if (!view.value.coreConnected) return 'bad'
  if (view.value.generating) return 'warn'
  if (view.value.capturing) return 'ok'
  return 'muted'
})

const current = computed(() => view.value.current)
const questionTypeLabel = computed(
  () => QUESTION_TYPE_LABELS[current.value?.questionType ?? 'general'] ?? current.value?.questionType ?? '通用',
)
const answerStateLabel = computed(() => {
  const item = current.value
  if (!item) return '等待'
  if (item.revoked) return '已撤销'
  if (item.draft && item.state === 'running') return '草稿 · 识别中'
  if (item.draft && item.state === 'completed') return '草稿 · 待确认'
  return ANSWER_STATE_LABELS[item.state] ?? '等待'
})
const riskLabel = computed(() => RISK_LABELS[current.value?.risk ?? 'reviewing'] ?? '需核实')
const riskTone = computed(() => RISK_TONES[current.value?.risk ?? 'reviewing'] ?? 'warn')
const riskReasons = computed(() => current.value?.riskReasons ?? [])
const styleLabel = computed(() => answerStyleLabel(view.value.style))
const fontScale = computed(() => settings.value?.fontScale ?? 1)

async function update(patch: Partial<OverlaySettings>): Promise<void> {
  try {
    const next = await window.copilot.updateOverlaySettings(patch)
    applySettings(next)
    error.value = null
  } catch (cause) {
    error.value = describe(cause)
  }
}

async function refreshStatus(): Promise<void> {
  try {
    const snap = await window.copilot.snapshot()
    state.setCore(snap.core)
    state.setAudio(snap.audio)
    sync()
    error.value = null
  } catch (cause) {
    error.value = describe(cause)
    // 继续抛给 StatusPoller，用于统计连续失败并退避重试。
    throw cause
  }
}

async function toggleCapture(): Promise<void> {
  try {
    if (view.value.capturing) {
      await window.copilot.stopCapture()
      state.setCapture(false)
    } else {
      // 默认只采集 loopback（面试官）；麦克风需在设置中显式开启，避免自己回答被误识别。
      await window.copilot.startCapture({ loopback: true, mic: false })
      state.setCapture(true)
    }
    error.value = null
  } catch (cause) {
    error.value = describe(cause)
  }
  sync()
}

async function cancel(): Promise<void> {
  const requestId = state.currentRequestId()
  if (!requestId) return
  try {
    await window.copilot.cancelAnswer(requestId)
    error.value = null
  } catch (cause) {
    error.value = describe(cause)
  }
}

async function regenerate(style?: AnswerStyleKey): Promise<void> {
  const requestId = state.currentRequestId()
  if (!requestId) return
  try {
    if (style) {
      state.setStyle(style)
      void update({ answerStyle: style })
    }
    await window.copilot.regenerateAnswer(requestId, style ?? view.value.style)
    error.value = null
  } catch (cause) {
    error.value = describe(cause)
  }
}

function cycleStyle(): void {
  const next = state.cycleStyle()
  void update({ answerStyle: next })
}

function selectHistory(requestId: string): void {
  if (state.selectHistory(requestId)) sync()
}

function adjustFont(delta: number): void {
  const currentScale = settings.value?.fontScale ?? 1
  void update({ fontScale: Math.min(FONT_SCALE_MAX, Math.max(FONT_SCALE_MIN, currentScale + delta)) })
}

function adjustOpacity(delta: number): void {
  const currentOpacity = settings.value?.opacity ?? 0.94
  void update({ opacity: Math.min(OPACITY_MAX, Math.max(OPACITY_MIN, currentOpacity + delta)) })
}

function toggleProtection(): void {
  void update({ contentProtection: !(settings.value?.contentProtection ?? true) })
}

async function handleCommand(command: OverlayCommand): Promise<void> {
  if (command.kind === 'shortcut-failed') {
    state.setNotice(`快捷键被占用：${command.failed.map((item) => item.action).join('、')}`)
    sync()
    return
  }
  switch (command.action) {
    case 'toggle-capture':
      await toggleCapture()
      break
    case 'cancel':
      await cancel()
      break
    case 'regenerate':
      await regenerate()
      break
    case 'cycle-style':
      cycleStyle()
      break
    case 'shorter':
      await regenerate('concise')
      break
    case 'detailed':
      await regenerate('detailed')
      break
    default:
      break
  }
}

onMounted(async () => {
  try {
    applySettings(await window.copilot.overlaySettings())
  } catch (cause) {
    error.value = describe(cause)
  }
  try {
    await refreshStatus()
  } catch {
    // 首次失败由 StatusPoller 退避重试
  }
  unsubscribers.push(
    window.copilot.onCoreStatus((status: CoreStatus) => {
      const wasConnected = state.snapshot().coreConnected
      state.setCore(status)
      sync()
      if (status.phase === 'connected' && !wasConnected) {
        // 恢复连接后主动同步一次状态（轮询仅作兜底）
        void statusPoller?.pollNow()
      }
    }),
  )
  unsubscribers.push(
    window.copilot.onAnswerEvent((event: AnswerEvent) => {
      // T6：在收到事件回调中立即取时间；只有首个有效非空 answer.delta 才会被记录。
      const receivedAtMs = Date.now()
      const accepted = state.applyAnswer(event)
      const pendingDisplay = latencyTracker.handleEvent(event, accepted, receivedAtMs)
      if (pendingDisplay) {
        sync()
        latencyTracker.trackDisplay(pendingDisplay)
        return
      }
      scheduleSync()
    }),
  )
  unsubscribers.push(
    window.copilot.onTranscriptEvent((event: TranscriptEvent) => {
      state.applyTranscript(event)
      scheduleSync()
    }),
  )
  unsubscribers.push(
    window.copilot.onOverlaySettings((next: OverlaySettings) => {
      applySettings(next)
    }),
  )
  unsubscribers.push(
    window.copilot.onOverlayCommand((command: OverlayCommand) => {
      void handleCommand(command)
    }),
  )
  statusPoller = new StatusPoller(refreshStatus, {
    baseIntervalMs: 2500,
    minFailureDelayMs: 1000,
    maxIntervalMs: 15_000,
    onError: (cause) => {
      error.value = describe(cause)
    },
  })
  statusPoller.start()
})

onUnmounted(() => {
  statusPoller?.stop()
  statusPoller = undefined
  if (syncFrame !== null && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(syncFrame)
    syncFrame = null
  }
  latencyTracker.dispose()
  for (const unsubscribe of unsubscribers.splice(0)) unsubscribe()
})
</script>

<template>
  <div class="overlay-root" :style="{ '--font-scale': fontScale }">
    <header class="drag-bar">
      <span class="title">RealTime Copilot</span>
      <span class="pill" :data-tone="statusTone">{{ statusText }}</span>
      <span class="spacer" />
      <button type="button" class="icon" title="减小字号" @click="adjustFont(-0.1)">A-</button>
      <button type="button" class="icon" title="增大字号" @click="adjustFont(0.1)">A+</button>
      <button type="button" class="icon" title="降低不透明度" @click="adjustOpacity(-0.05)">◐-</button>
      <button type="button" class="icon" title="提高不透明度" @click="adjustOpacity(0.05)">◐+</button>
      <button
        type="button"
        class="icon"
        :data-active="settings?.contentProtection ?? true"
        title="屏幕共享内容保护"
        @click="toggleProtection"
      >
        护
      </button>
      <button type="button" class="icon" title="隐藏悬浮窗" @click="update({ visible: false })">×</button>
    </header>

    <section class="status-area" data-testid="status-area">
      <span class="chip" :data-tone="view.coreConnected ? 'ok' : 'bad'">
        Core {{ view.coreConnected ? '已连接' : '未连接' }}
      </span>
      <span class="chip" :data-tone="view.audioConnected ? 'ok' : 'muted'">
        音频 {{ view.audioConnected ? '已连接' : '不可用' }}
      </span>
      <span class="chip" :data-tone="view.generating ? 'warn' : 'muted'">
        AI {{ view.generating ? '生成中' : '空闲' }}
      </span>
      <span class="chip" :data-tone="view.contentProtection ? 'ok' : 'muted'">
        保护 {{ view.contentProtection ? '开' : '关' }}
      </span>
    </section>

    <section class="question-area" data-testid="question-area">
      <div class="section-head">
        <span>面试问题</span>
        <span class="muted">{{ questionTypeLabel }} · {{ styleLabel }}</span>
      </div>
      <p class="question-text">{{ current?.question || '等待面试官提问…' }}</p>
      <p v-if="view.partialText" class="transcript partial">… {{ view.partialText }}</p>
      <p v-else-if="view.finals.length > 0" class="transcript">{{ view.finals[view.finals.length - 1] }}</p>
    </section>

    <section class="answer-area" data-testid="answer-area">
      <div class="section-head">
        <span>AI 回答</span>
        <span class="muted">
          {{ answerStateLabel }}
          <span v-if="current?.draft" class="pill" data-tone="warn">识别中 / 草稿</span>
          <span v-if="current?.revoked" class="pill" data-tone="muted">已撤销</span>
          <span v-if="current && !current.revoked" class="pill" :data-tone="riskTone">{{ riskLabel }}</span>
        </span>
      </div>
      <pre class="answer-text">{{ current?.revoked ? '（草稿已撤销，不再作为有效答案）' : (current?.answer || (current ? (current.draft ? '识别中，草稿答案准备中…' : '思考中…') : '等待回答…')) }}</pre>
      <p v-if="current && !current.revoked && current.risk !== 'safe' && riskReasons.length > 0" class="notice risk">
        {{ riskReasons.join('；') }}
      </p>
    </section>

    <section class="actions-area" data-testid="actions-area">
      <div class="row">
        <button type="button" class="primary" @click="toggleCapture">
          {{ view.capturing ? '暂停采集' : '开始采集' }}
        </button>
        <button type="button" :disabled="!current" @click="regenerate()">重新生成</button>
        <button type="button" :disabled="!current" @click="regenerate('concise')">简短回答</button>
        <button type="button" :disabled="!current" @click="regenerate('detailed')">详细回答</button>
        <button type="button" :disabled="!current || current.state !== 'running'" @click="cancel">取消生成</button>
        <button type="button" @click="cycleStyle">切换风格：{{ styleLabel }}</button>
      </div>
      <div v-if="view.history.length > 0" class="row history">
        <span class="muted">历史</span>
        <button
          v-for="item in view.history.slice(0, 6)"
          :key="item.requestId"
          type="button"
          class="history-item"
          :class="{ active: item.requestId === current?.requestId }"
          :title="item.question"
          @click="selectHistory(item.requestId)"
        >
          {{ item.question.slice(0, 14) || '（无问题文本）' }}
        </button>
      </div>
      <p v-if="error || view.notice" class="notice">{{ error || view.notice }}</p>
      <div class="row styles">
        <button
          v-for="option in ANSWER_STYLES"
          :key="option.key"
          type="button"
          class="style-chip"
          :class="{ active: option.key === view.style }"
          @click="update({ answerStyle: option.key })"
        >
          {{ option.label }}
        </button>
      </div>
    </section>
  </div>
</template>
