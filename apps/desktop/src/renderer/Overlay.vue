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
import type { ScreenshotBridgeEvent, ScreenshotMode, ScreenshotState, ScreenshotTaskMode } from '../shared/screenshot'
import { SCREENSHOT_MODES, SCREENSHOT_STATE_LABELS, isTerminalScreenshotState } from '../shared/screenshot'
import { AnswerLatencyTracker } from './services/answer-latency'
import { OverlayState, type OverlayView } from './services/overlay-state'
import {
  ScreenshotOverlayState,
  type ScreenshotEventLike,
  type ScreenshotSnapshot,
} from './services/screenshot-state'
import {
  copyTextToClipboard,
  formatCaptureTime,
  highlightCode,
  parseProgrammingAnswer,
  type ParsedAnswerBlock,
} from './services/screenshot-format'
import { StatusPoller } from './services/status-poller'

type WorkspaceMode = 'voice' | 'screenshot'
type ScreenshotDetailStyle = 'detailed' | 'concise'

const state = new OverlayState()
const view = ref<OverlayView>(state.snapshot())
const settings = ref<OverlaySettings | null>(null)
const error = ref<string | null>(null)
const unsubscribers: (() => void)[] = []
let statusPoller: StatusPoller | undefined

// V2.2 PR5：截图问答独立渲染态，与语音 OverlayState 互不覆盖。
const activeMode = ref<WorkspaceMode>('voice')
const screenshotState = new ScreenshotOverlayState()
const screenshotSnapshot = ref<ScreenshotSnapshot>(screenshotState.snapshot())
const screenshotDetailStyle = ref<ScreenshotDetailStyle>('detailed')
const screenshotNotice = ref<string | null>(null)
const screenshotError = ref<string | null>(null)
const followUpQuestion = ref('')
const followUpPending = ref(false)
const showScreenshotHistory = ref(false)
const pendingScreenshotDisplay = new Map<string, { receivedAtMs: number; delta: string }>()
const MAX_PENDING_SCREENSHOT_DISPLAY = 16
let screenshotSyncFrame: number | null = null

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

function syncScreenshot(): void {
  screenshotSnapshot.value = screenshotState.snapshot()
}

function scheduleScreenshotSync(): void {
  if (screenshotSyncFrame !== null) return
  if (typeof requestAnimationFrame !== 'function') {
    syncScreenshot()
    return
  }
  screenshotSyncFrame = requestAnimationFrame(() => {
    screenshotSyncFrame = null
    syncScreenshot()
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

// ---------------------------------------------------------------- 截图问答展示
const currentScreenshot = computed(() => screenshotSnapshot.value.current)
const screenshotActive = computed(() => {
  const item = currentScreenshot.value
  return item ? !isTerminalScreenshotState(item.state) : false
})
const screenshotModeLabel = computed(() => {
  const mode: ScreenshotTaskMode | undefined = currentScreenshot.value?.mode
  if (mode === 'follow_up') return '截图追问'
  return SCREENSHOT_MODES.find((item) => item.key === mode)?.label ?? '截图问答'
})
const screenshotStateLabel = computed(() => {
  const value: ScreenshotState = currentScreenshot.value?.state ?? 'idle'
  return SCREENSHOT_STATE_LABELS[value] ?? '等待截图'
})
const screenshotStateTone = computed(() => {
  switch (currentScreenshot.value?.state) {
    case 'completed':
      return 'ok'
    case 'answering':
    case 'recognizing':
    case 'preprocessing':
    case 'capturing':
      return 'warn'
    case 'failed':
    case 'timeout':
      return 'bad'
    default:
      return 'muted'
  }
})
const screenshotCaptureTime = computed(() => formatCaptureTime(currentScreenshot.value?.capturedAt))
const screenshotRecognitionLabel = computed(() => {
  switch (currentScreenshot.value?.state) {
    case 'capturing':
      return '等待采集完成'
    case 'preprocessing':
      return '预处理中'
    case 'recognizing':
      return '识别题目中'
    case 'answering':
    case 'completed':
      return currentScreenshot.value.recognition ? '题目已识别' : '等待识别'
    case 'failed':
    case 'timeout':
      return '识别或回答失败'
    case 'cancelled':
      return '已取消'
    default:
      return '尚未开始'
  }
})

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0) : []
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}

const screenshotRecognition = computed(() => {
  const raw = currentScreenshot.value?.recognition
  if (!raw) return null
  const record = asRecord(raw)
  const codeBlocks = (Array.isArray(record.codeBlocks) ? record.codeBlocks : [])
    .map((item) => {
      const block = asRecord(item)
      return {
        language: typeof block.language === 'string' ? block.language : '',
        code: typeof block.code === 'string' ? block.code : '',
      }
    })
    .filter((block) => block.code.trim().length > 0)
  const tables = (Array.isArray(record.tables) ? record.tables : [])
    .map((item) => {
      const table = asRecord(item)
      return {
        title: typeof table.title === 'string' ? table.title : '',
        headers: stringList(table.headers),
        rows: (Array.isArray(table.rows) ? table.rows : [])
          .map((row) => stringList(row))
          .filter((row) => row.length > 0),
      }
    })
    .filter((table) => table.headers.length > 0 || table.rows.length > 0)
  const diagrams = (Array.isArray(record.diagrams) ? record.diagrams : [])
    .map((item) => {
      const diagram = asRecord(item)
      return {
        kind: typeof diagram.kind === 'string' ? diagram.kind : 'diagram',
        description: typeof diagram.description === 'string' ? diagram.description : '',
      }
    })
    .filter((diagram) => diagram.description.trim().length > 0)
  return {
    questionText: typeof record.questionText === 'string' ? record.questionText : '',
    programmingLanguage: typeof record.programmingLanguage === 'string' ? record.programmingLanguage : '',
    requirements: stringList(record.requirements),
    constraints: stringList(record.constraints),
    inputFormat: typeof record.inputFormat === 'string' ? record.inputFormat : '',
    outputFormat: typeof record.outputFormat === 'string' ? record.outputFormat : '',
    examples: stringList(record.examples),
    codeBlocks,
    tables,
    diagrams,
    confidence:
      typeof record.confidence === 'number' && Number.isFinite(record.confidence)
        ? Math.round(Math.max(0, Math.min(1, record.confidence)) * 100)
        : null,
    warnings: stringList(record.recognitionWarnings),
    uncertain: record.uncertain === true,
    source: typeof record.source === 'string' ? record.source : '',
  }
})

const screenshotSections = computed(() => parseProgrammingAnswer(currentScreenshot.value?.answer ?? '').sections)
const screenshotHistory = computed(() => screenshotSnapshot.value.history)

function blockText(block: ParsedAnswerBlock): string {
  return block.kind === 'text' ? block.text : ''
}

function blockCode(block: ParsedAnswerBlock): string {
  return block.kind === 'code' ? block.code : ''
}

function blockLanguage(block: ParsedAnswerBlock): string {
  return block.kind === 'code' ? (block.language ?? '') : ''
}

function blockHighlighted(block: ParsedAnswerBlock): string {
  return block.kind === 'code' ? highlightCode(block.code, block.language) : ''
}

function scheduleScreenshotDisplayReport(requestId: string): void {
  void nextTick().then(() => {
    const check = (): void => {
      const pending = pendingScreenshotDisplay.get(requestId)
      if (!pending) return
      if (currentScreenshot.value?.requestId !== requestId) return
      if (typeof document === 'undefined') return
      const element = document.querySelector('.screenshot-answer')
      if (!element) return
      const text = element.textContent ?? ''
      if (!text.includes(pending.delta)) return
      if (typeof element.getBoundingClientRect === 'function') {
        const rect = element.getBoundingClientRect()
        if (rect.width <= 0 || rect.height <= 0) return
      }
      pendingScreenshotDisplay.delete(requestId)
      void window.copilot
        .reportScreenshotLatency({
          requestId,
          receivedAtMs: pending.receivedAtMs,
          displayedAtMs: Date.now(),
        })
        .catch(() => undefined)
    }
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(check)
    } else {
      check()
    }
  })
}

function handleScreenshotEvent(event: ScreenshotBridgeEvent): void {
  const receivedAtMs = Date.now()
  const requestId = (event as { requestId?: unknown }).requestId
  const accepted = screenshotState.apply(event as ScreenshotEventLike, receivedAtMs)
  if (!accepted) return
  const type = event.type
  if (type === 'capture.started' || type === 'screenshot.started') {
    activeMode.value = 'screenshot'
  }
  if (typeof requestId === 'string' && requestId.length > 0) {
    if (type === 'screenshot.delta') {
      const payload = asRecord((event as { payload?: unknown }).payload)
      const delta = typeof payload.delta === 'string' ? payload.delta : ''
      if (delta.trim() && !pendingScreenshotDisplay.has(requestId)) {
        pendingScreenshotDisplay.set(requestId, { receivedAtMs, delta: delta.slice(0, 120) })
        while (pendingScreenshotDisplay.size > MAX_PENDING_SCREENSHOT_DISPLAY) {
          const oldest = pendingScreenshotDisplay.keys().next().value
          if (oldest === undefined) break
          pendingScreenshotDisplay.delete(oldest)
        }
        scheduleScreenshotDisplayReport(requestId)
      }
    }
    if (type === 'screenshot.completed' || type === 'screenshot.cancelled' || type === 'screenshot.failed') {
      pendingScreenshotDisplay.delete(requestId)
    }
  }
  scheduleScreenshotSync()
}

async function startScreenshot(mode: ScreenshotMode): Promise<void> {
  screenshotError.value = null
  screenshotNotice.value = null
  activeMode.value = 'screenshot'
  try {
    await window.copilot.captureScreenshot(mode)
  } catch (cause) {
    screenshotError.value = describe(cause)
  }
}

async function cancelCurrentScreenshot(): Promise<void> {
  const requestId = currentScreenshot.value?.requestId
  if (!requestId) return
  try {
    await window.copilot.cancelScreenshot(requestId)
    screenshotError.value = null
  } catch (cause) {
    screenshotError.value = describe(cause)
  }
}

async function submitFollowUp(): Promise<void> {
  const requestId = currentScreenshot.value?.requestId
  const question = followUpQuestion.value.trim()
  if (!requestId || !question || followUpPending.value) return
  followUpPending.value = true
  screenshotError.value = null
  screenshotNotice.value = null
  try {
    await window.copilot.screenshotFollowUp(requestId, question, screenshotDetailStyle.value)
    followUpQuestion.value = ''
    screenshotNotice.value = '已发送追问'
  } catch (cause) {
    screenshotError.value = describe(cause)
  } finally {
    followUpPending.value = false
  }
}

async function regenerateScreenshot(style?: ScreenshotDetailStyle): Promise<void> {
  const requestId = currentScreenshot.value?.requestId
  if (!requestId) return
  const chosen = style ?? screenshotDetailStyle.value
  screenshotDetailStyle.value = chosen
  screenshotError.value = null
  screenshotNotice.value = null
  try {
    await window.copilot.screenshotRegenerate(requestId, chosen)
    screenshotNotice.value = `已按${chosen === 'concise' ? '简洁' : '详细'}模式重新生成`
  } catch (cause) {
    screenshotError.value = describe(cause)
  }
}

async function reanalyzeScreenshot(): Promise<void> {
  const requestId = currentScreenshot.value?.requestId
  if (!requestId) return
  screenshotError.value = null
  screenshotNotice.value = null
  try {
    await window.copilot.reanalyzeScreenshot(requestId, screenshotDetailStyle.value)
    screenshotNotice.value = '已重新分析当前截图'
  } catch (cause) {
    screenshotError.value = describe(cause)
  }
}

async function clearCurrentScreenshot(): Promise<void> {
  const requestId = currentScreenshot.value?.requestId
  if (!requestId) return
  try {
    if (screenshotActive.value) {
      await window.copilot.cancelScreenshot(requestId)
    }
    await window.copilot.forgetScreenshot(requestId)
  } catch (cause) {
    screenshotError.value = describe(cause)
  } finally {
    pendingScreenshotDisplay.delete(requestId)
    screenshotState.clearCurrent()
    showScreenshotHistory.value = false
    screenshotNotice.value = null
    syncScreenshot()
  }
}

async function saveCurrentScreenshot(): Promise<void> {
  const requestId = currentScreenshot.value?.requestId
  if (!requestId) return
  screenshotError.value = null
  screenshotNotice.value = null
  try {
    const result = await window.copilot.saveScreenshot(requestId)
    screenshotNotice.value = result.saved ? '截图已保存到本地' : '已取消保存'
  } catch (cause) {
    screenshotError.value = describe(cause)
  }
}

async function clearAllScreenshotHistory(): Promise<void> {
  screenshotError.value = null
  screenshotNotice.value = null
  try {
    const result = await window.copilot.clearScreenshotHistory()
    pendingScreenshotDisplay.clear()
    screenshotState.clearHistory()
    showScreenshotHistory.value = false
    syncScreenshot()
    screenshotNotice.value = `已清空截图历史（${result.cleared} 条）并清理本地临时截图`
  } catch (cause) {
    screenshotError.value = describe(cause)
  }
}

function selectScreenshotHistory(requestId: string): void {
  if (screenshotState.select(requestId)) {
    showScreenshotHistory.value = false
    syncScreenshot()
  }
}

async function copyCode(code: string): Promise<void> {
  const ok = await copyTextToClipboard(code)
  screenshotNotice.value = ok ? '代码已复制到剪贴板' : '复制失败，请手动选择代码复制'
}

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
    case 'screenshot':
      await startScreenshot(settings.value?.screenshotMode ?? 'region')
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
    window.copilot.onScreenshotEvent((event: ScreenshotBridgeEvent) => {
      handleScreenshotEvent(event)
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
  if (screenshotSyncFrame !== null && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(screenshotSyncFrame)
    screenshotSyncFrame = null
  }
  pendingScreenshotDisplay.clear()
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

    <nav class="mode-tabs" role="tablist" aria-label="工作模式">
      <button
        type="button"
        role="tab"
        :aria-selected="activeMode === 'voice'"
        :class="{ active: activeMode === 'voice' }"
        data-testid="mode-voice"
        @click="activeMode = 'voice'"
      >
        语音问答
      </button>
      <button
        type="button"
        role="tab"
        :aria-selected="activeMode === 'screenshot'"
        :class="{ active: activeMode === 'screenshot' }"
        data-testid="mode-screenshot"
        @click="activeMode = 'screenshot'"
      >
        截图问答
        <span v-if="screenshotActive" class="dot" title="截图任务进行中" />
      </button>
    </nav>

    <!-- 语音问答模式：保持 V2.1 行为不变 -->
    <template v-if="activeMode === 'voice'">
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
    </template>

    <!-- 截图问答模式：独立任务状态与展示，不回写语音状态 -->
    <template v-else>
      <section class="screenshot-top" data-testid="screenshot-top">
        <div class="row screenshot-head">
          <span class="chip" data-tone="ok">{{ screenshotModeLabel }}</span>
          <span class="chip" :data-tone="screenshotStateTone" data-testid="screenshot-state">{{ screenshotStateLabel }}</span>
          <span v-if="screenshotCaptureTime" class="chip" data-tone="muted">截图 {{ screenshotCaptureTime }}</span>
          <span class="chip" data-tone="muted" data-testid="screenshot-recognition-state">{{ screenshotRecognitionLabel }}</span>
          <span class="spacer" />
          <button
            type="button"
            class="danger"
            :disabled="!screenshotActive"
            data-testid="screenshot-cancel"
            @click="cancelCurrentScreenshot"
          >
            取消任务
          </button>
        </div>
        <div class="row screenshot-capture-row">
          <span class="muted">新建截图</span>
          <button
            v-for="item in SCREENSHOT_MODES"
            :key="item.key"
            type="button"
            :data-testid="`screenshot-start-${item.key}`"
            @click="startScreenshot(item.key)"
          >
            {{ item.label }}
          </button>
        </div>
      </section>

      <div v-if="showScreenshotHistory" class="screenshot-history" data-testid="screenshot-history">
        <div class="section-head">
          <span>截图历史（{{ screenshotHistory.length }}）</span>
          <span class="spacer" />
          <button
            type="button"
            class="icon"
            :disabled="screenshotHistory.length === 0"
            data-testid="screenshot-history-clear"
            @click="clearAllScreenshotHistory"
          >
            清空历史
          </button>
          <button type="button" class="icon" @click="showScreenshotHistory = false">关闭</button>
        </div>
        <p v-if="screenshotHistory.length === 0" class="muted">还没有截图记录。</p>
        <button
          v-for="item in screenshotHistory"
          :key="item.requestId"
          type="button"
          class="history-card"
          :class="{ active: item.requestId === currentScreenshot?.requestId }"
          @click="selectScreenshotHistory(item.requestId)"
        >
          <span class="history-state">{{ SCREENSHOT_STATE_LABELS[item.state] }}</span>
          <span class="history-title">{{ String(item.recognition?.questionText ?? item.answer ?? '（等待识别）').slice(0, 46) }}</span>
          <span class="history-time">{{ formatCaptureTime(item.capturedAt ?? item.createdAt) }}</span>
        </button>
      </div>

      <div class="screenshot-scroll" data-testid="screenshot-body">
        <div v-if="!currentScreenshot" class="screenshot-empty">
          <p>按 <strong>Ctrl + Shift + Q</strong> 或点击上方按钮开始截图问答。</p>
          <p class="muted">截图仅用于本次识别与回答；本地 OCR 优先，远程视觉模型默认关闭并需显式配置。</p>
        </div>

        <template v-else>
          <div class="screenshot-preview-row">
            <img
              v-if="currentScreenshot.previewDataUrl"
              class="screenshot-preview"
              :src="currentScreenshot.previewDataUrl"
              alt="当前截图本地预览"
            />
            <div class="preview-meta">
              <div class="muted">
                任务 {{ currentScreenshot.requestId.slice(0, 18) }} · 图片 {{ currentScreenshot.imageCount }} 张
              </div>
              <div v-if="currentScreenshot.errorLabel" class="notice risk" data-testid="screenshot-error">
                {{ currentScreenshot.errorLabel }}
              </div>
            </div>
          </div>

          <section class="recognition-card" data-testid="screenshot-recognition">
            <div class="section-head">
              <span>题目识别结果</span>
              <span class="muted">
                <template v-if="screenshotRecognition">
                  {{ screenshotRecognition.programmingLanguage || '未知语言' }}
                  <template v-if="screenshotRecognition.confidence !== null"> · 置信度 {{ screenshotRecognition.confidence }}%</template>
                </template>
                <template v-else>等待识别…</template>
              </span>
            </div>
            <template v-if="screenshotRecognition">
              <p v-if="screenshotRecognition.uncertain" class="notice risk" data-testid="screenshot-uncertain">
                识别结果可能不完整，请核对题目条件后再采用；未看清的约束不会被编造。
              </p>
              <p v-if="screenshotRecognition.questionText" class="question-text">{{ screenshotRecognition.questionText }}</p>
              <p v-else class="muted">尚未提取到题目正文。</p>
              <div v-if="screenshotRecognition.requirements.length > 0" class="recognition-group">
                <span class="group-title">要求</span>
                <ul>
                  <li v-for="(item, index) in screenshotRecognition.requirements" :key="index">{{ item }}</li>
                </ul>
              </div>
              <div v-if="screenshotRecognition.constraints.length > 0" class="recognition-group">
                <span class="group-title">约束</span>
                <ul>
                  <li v-for="(item, index) in screenshotRecognition.constraints" :key="index">{{ item }}</li>
                </ul>
              </div>
              <dl v-if="screenshotRecognition.inputFormat || screenshotRecognition.outputFormat" class="recognition-dl">
                <template v-if="screenshotRecognition.inputFormat">
                  <dt>输入格式</dt>
                  <dd>{{ screenshotRecognition.inputFormat }}</dd>
                </template>
                <template v-if="screenshotRecognition.outputFormat">
                  <dt>输出格式</dt>
                  <dd>{{ screenshotRecognition.outputFormat }}</dd>
                </template>
              </dl>
              <div v-if="screenshotRecognition.examples.length > 0" class="recognition-group">
                <span class="group-title">示例</span>
                <pre class="recognition-example">{{ screenshotRecognition.examples.join('\n') }}</pre>
              </div>
              <div v-for="(block, index) in screenshotRecognition.codeBlocks" :key="`rec-code-${index}`" class="code-card">
                <div class="code-head">
                  <span>{{ block.language || '识别到的代码' }}</span>
                  <button type="button" class="icon" @click="copyCode(block.code)">复制</button>
                </div>
                <pre class="code-body"><code v-html="highlightCode(block.code, block.language || null)"></code></pre>
              </div>
              <table v-for="(table, index) in screenshotRecognition.tables" :key="`rec-table-${index}`" class="recognition-table">
                <caption v-if="table.title">{{ table.title }}</caption>
                <thead v-if="table.headers.length > 0">
                  <tr>
                    <th v-for="(header, hIndex) in table.headers" :key="hIndex">{{ header }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(row, rIndex) in table.rows" :key="rIndex">
                    <td v-for="(cell, cIndex) in row" :key="cIndex">{{ cell }}</td>
                  </tr>
                </tbody>
              </table>
              <div v-if="screenshotRecognition.diagrams.length > 0" class="recognition-group">
                <span class="group-title">图表 / 架构</span>
                <ul>
                  <li v-for="(diagram, index) in screenshotRecognition.diagrams" :key="index">
                    [{{ diagram.kind }}] {{ diagram.description }}
                  </li>
                </ul>
              </div>
              <p v-if="screenshotRecognition.warnings.length > 0" class="notice" data-testid="screenshot-warnings">
                识别提示：{{ screenshotRecognition.warnings.join('；') }}
              </p>
            </template>
            <p v-else class="muted">等待 OCR / Vision 返回题目内容…</p>
          </section>

          <section class="screenshot-answer-card" data-testid="screenshot-answer">
            <div class="section-head">
              <span>编程题回答</span>
              <span class="muted">
                {{ screenshotDetailStyle === 'concise' ? '简洁模式' : '详细模式' }}
                <span v-if="screenshotActive && !screenshotSections.length" class="pill" data-tone="warn">生成中</span>
              </span>
            </div>
            <div class="screenshot-answer">
              <p v-if="!screenshotSections.length && screenshotActive" class="muted">正在组织解题思路与代码…</p>
              <p v-else-if="!screenshotSections.length" class="muted">暂无回答内容。</p>
              <section v-for="section in screenshotSections" :key="section.key" class="answer-section">
                <h3 class="answer-section-title">{{ section.title }}</h3>
                <template v-for="(block, blockIndex) in section.blocks" :key="`${section.key}-${blockIndex}`">
                  <div v-if="block.kind === 'code'" class="code-card">
                    <div class="code-head">
                      <span>{{ blockLanguage(block) || '代码' }}</span>
                      <button type="button" class="icon" @click="copyCode(blockCode(block))">复制代码</button>
                    </div>
                    <pre class="code-body"><code v-html="blockHighlighted(block)"></code></pre>
                  </div>
                  <p v-else class="answer-paragraph">{{ blockText(block) }}</p>
                </template>
              </section>
            </div>
          </section>
        </template>
      </div>

      <section class="screenshot-actions" data-testid="screenshot-actions">
        <form class="follow-up-form" @submit.prevent="submitFollowUp">
          <input
            v-model="followUpQuestion"
            type="text"
            class="follow-up-input"
            placeholder="继续提问：为什么这样写？有没有更优解？"
            :disabled="!currentScreenshot || followUpPending"
            maxlength="2000"
            data-testid="screenshot-followup-input"
          />
          <button
            type="submit"
            class="primary"
            :disabled="!currentScreenshot || !followUpQuestion.trim() || followUpPending"
            data-testid="screenshot-followup-submit"
          >
            {{ followUpPending ? '发送中…' : '继续提问' }}
          </button>
        </form>
        <div class="row screenshot-toolbar">
          <button type="button" :disabled="!currentScreenshot" data-testid="screenshot-reanalyze" @click="reanalyzeScreenshot">
            重新分析
          </button>
          <button type="button" :disabled="!currentScreenshot" data-testid="screenshot-regenerate" @click="regenerateScreenshot()">
            重新生成
          </button>
          <div class="style-toggle" role="group" aria-label="回答详细程度">
            <button
              type="button"
              :class="{ active: screenshotDetailStyle === 'detailed' }"
              data-testid="screenshot-style-detailed"
              @click="screenshotDetailStyle !== 'detailed' && regenerateScreenshot('detailed')"
            >
              详细
            </button>
            <button
              type="button"
              :class="{ active: screenshotDetailStyle === 'concise' }"
              data-testid="screenshot-style-concise"
              @click="screenshotDetailStyle !== 'concise' && regenerateScreenshot('concise')"
            >
              简洁
            </button>
          </div>
          <button
            type="button"
            :disabled="!currentScreenshot || !currentScreenshot.previewDataUrl"
            data-testid="screenshot-save"
            @click="saveCurrentScreenshot"
          >
            保存截图
          </button>
          <button type="button" :disabled="!currentScreenshot" data-testid="screenshot-clear" @click="clearCurrentScreenshot">
            清除当前截图
          </button>
          <button
            type="button"
            :data-active="showScreenshotHistory"
            data-testid="screenshot-history-toggle"
            @click="showScreenshotHistory = !showScreenshotHistory"
          >
            历史记录
          </button>
        </div>
        <p v-if="screenshotError" class="notice" data-testid="screenshot-action-error">{{ screenshotError }}</p>
        <p v-else-if="screenshotNotice" class="muted" data-testid="screenshot-notice">{{ screenshotNotice }}</p>
      </section>
    </template>
  </div>
</template>
