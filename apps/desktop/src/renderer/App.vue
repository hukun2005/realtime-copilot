<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import type { DesktopSnapshot } from '../shared/status'
import type { AnswerEvent, ResumeProjectRecord, ResumeRecord, TranscriptEvent } from '../shared/bridge'
import type { AnswerStyleKey, OverlayAction, OverlaySettings } from '../shared/overlay'
import {
  ANSWER_STYLES,
  FONT_SCALE_MAX,
  FONT_SCALE_MIN,
  OPACITY_MAX,
  OPACITY_MIN,
  OVERLAY_ACTIONS,
} from '../shared/overlay'
import {
  AUDIO_POLICY_OPTIONS,
  captureModeLabel,
  captureStateLabel,
  captureStateTone,
  describePrivacy,
  errorMessageFromUnknown,
  formatClock,
  formatDbfs,
  levelPercentFromDbfs,
  tencentStateLabel,
  tencentStateTone,
  type AudioPolicy,
  type AudioSelectRequest,
  type AudioSourcesSnapshot,
} from '../shared/audio'
import { AnswerStore, type AnswerSessionState } from './services/answer-store'
import { StatusPoller } from './services/status-poller'

const snapshot = ref<DesktopSnapshot | null>(null)
const error = ref<string | null>(null)
type View = 'dashboard' | 'resume' | 'github' | 'analysis' | 'knowledge' | 'settings'
const activeView = ref<View>('dashboard')
const views: { id: View; label: string }[] = [
  { id: 'dashboard', label: '总览' },
  { id: 'resume', label: '简历' },
  { id: 'github', label: 'GitHub' },
  { id: 'analysis', label: '代码分析' },
  { id: 'knowledge', label: '知识库' },
  { id: 'settings', label: '设置' },
]
const resumes = ref<ResumeRecord[]>([])
const resumeError = ref<string | null>(null)
const uploading = ref(false)
const edits = ref<Record<string, { tech: string; github: string }>>({})
const answerStore = new AnswerStore()
const answerView = ref<AnswerSessionState | null>(null)
const transcripts = ref<TranscriptEvent[]>([])
const micEnabled = ref(false)
const captureError = ref<string | null>(null)
const overlaySettings = ref<OverlaySettings | null>(null)
const shortcutDraft = ref<Record<OverlayAction, string>>({} as Record<OverlayAction, string>)
const settingsNotice = ref<string | null>(null)
const audioSources = ref<AudioSourcesSnapshot | null>(null)
const audioSourcesError = ref<string | null>(null)
const audioNotice = ref<string | null>(null)
const audioBusy = ref<string | null>(null)
const audioDiagnosticsOpen = ref(false)
const audioPolicyDraft = ref<AudioPolicy>('auto')
const audioManualSourceId = ref('')
const audioManualDeviceId = ref('')
const audioAllowFallback = ref(true)
let audioSourcesTimer: ReturnType<typeof setInterval> | undefined
let audioStatusTimer: ReturnType<typeof setInterval> | undefined
let unsubscribeTranscript: (() => void) | undefined
let unsubscribeAnswer: (() => void) | undefined
let unsubscribeSettings: (() => void) | undefined
let statusPoller: StatusPoller | undefined
let unsubscribe: (() => void) | undefined

const SHORTCUT_LABELS: Record<OverlayAction, string> = {
  toggle: '显示 / 隐藏悬浮窗',
  'toggle-capture': '开始 / 暂停采集',
  cancel: '取消生成',
  regenerate: '重新生成',
  'cycle-style': '切换回答风格',
  screenshot: '快捷截图问答',
  shorter: '简短回答',
  detailed: '详细回答',
}

function applyOverlaySettings(next: OverlaySettings): void {
  overlaySettings.value = next
  shortcutDraft.value = { ...next.shortcuts }
}

async function loadOverlaySettings(): Promise<void> {
  try {
    applyOverlaySettings(await window.copilot.overlaySettings())
  } catch (cause) {
    settingsNotice.value = cause instanceof Error ? cause.message : String(cause)
  }
}

async function updateOverlaySettings(patch: Partial<OverlaySettings>): Promise<void> {
  try {
    applyOverlaySettings(await window.copilot.updateOverlaySettings(patch))
    settingsNotice.value = '已保存'
  } catch (cause) {
    settingsNotice.value = cause instanceof Error ? cause.message : String(cause)
  }
}

function saveShortcuts(): void {
  void updateOverlaySettings({ shortcuts: { ...shortcutDraft.value } })
}

function setOverlayStyle(style: AnswerStyleKey): void {
  void updateOverlaySettings({ answerStyle: style })
}

const coreLabel = computed(() => {
  const phase = snapshot.value?.core.phase ?? 'idle'
  return {
    idle: '未连接',
    connecting: '连接中',
    connected: '已连接',
    closed: '已断开',
    error: '错误',
  }[phase]
})

const coreTone = computed(() => {
  const phase = snapshot.value?.core.phase ?? 'idle'
  if (phase === 'connected') return 'ok'
  if (phase === 'connecting') return 'warn'
  if (phase === 'idle') return 'muted'
  return 'bad'
})

const audioLabel = computed(() => {
  const audio = snapshot.value?.audio
  if (!audio || !audio.connected) return '不可用'
  return (audio.roles.audio ?? 0) > 0 ? '已连接' : '未连接'
})

const audioTone = computed(() => {
  const audio = snapshot.value?.audio
  if (!audio || !audio.connected) return 'muted'
  return (audio.roles.audio ?? 0) > 0 ? 'ok' : 'warn'
})

const modeLabel = computed(() => snapshot.value?.runtime.mode ?? '未知')

const aiLabel = computed(() => {
  const state = snapshot.value?.answer.state ?? 'UNKNOWN'
  const labels: Record<string, string> = {
    NOT_CONFIGURED: '未配置',
    CONFIGURED: '已配置',
    AVAILABLE: '可用',
    AUTH_ERROR: 'API Key 无效',
    PAYMENT_REQUIRED: '余额不足',
    RATE_LIMITED: '限流',
    TIMEOUT: '超时',
    NETWORK_ERROR: '网络错误',
    UPSTREAM_UNAVAILABLE: '服务不可用',
    UNKNOWN: '未知',
  }
  return labels[state] ?? state
})

const aiTone = computed(() => {
  const state = snapshot.value?.answer.state ?? 'UNKNOWN'
  if (state === 'CONFIGURED' || state === 'AVAILABLE') return 'ok'
  if (state === 'NOT_CONFIGURED' || state === 'UNKNOWN') return 'muted'
  return 'bad'
})

const problems = computed(() => {
  const items: string[] = []
  if (error.value) items.push(error.value)
  if (!snapshot.value) return items
  if (snapshot.value.core.error) items.push(snapshot.value.core.error)
  if (!snapshot.value.runtime.found) items.push(`未找到 runtime.json：${snapshot.value.runtime.path}`)
  if (snapshot.value.audio.error && snapshot.value.audio.connected === false && snapshot.value.core.phase === 'connected') {
    items.push(`音频状态不可读：${snapshot.value.audio.error}`)
  }
  return items
})

async function refresh(): Promise<void> {
  try {
    snapshot.value = await window.copilot.snapshot()
    error.value = null
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
    // 抛给 StatusPoller 以统计连续失败并退避重试
    throw cause
  }
}



async function startCapture(): Promise<void> {
  captureError.value = null
  try {
    await window.copilot.startCapture({ loopback: true, mic: micEnabled.value })
    void refreshAudioStatus()
    window.setTimeout(() => {
      void refreshAudioStatus()
    }, 800)
  } catch (cause) {
    captureError.value = cause instanceof Error ? cause.message : String(cause)
  }
}

async function stopCapture(): Promise<void> {
  captureError.value = null
  try {
    await window.copilot.stopCapture()
    void refreshAudioStatus()
    window.setTimeout(() => {
      void refreshAudioStatus()
    }, 500)
  } catch (cause) {
    captureError.value = cause instanceof Error ? cause.message : String(cause)
  }
}

const audioCapture = computed(() => audioSources.value?.capture ?? null)
const audioTencent = computed(() => audioSources.value?.tencentMeeting ?? null)
const audioPrivacy = computed(() => describePrivacy(audioSources.value))
const audioApplications = computed(() => audioSources.value?.applications ?? [])
const audioPlaybackDevices = computed(() =>
  (audioSources.value?.devices ?? []).filter((device) => device.direction === 'playback' && device.isAvailable),
)
const audioCaptureModeLabel = computed(() =>
  captureModeLabel(audioCapture.value?.captureSource?.captureMode ?? audioCapture.value?.mode),
)
const audioCaptureSourceName = computed(() => {
  const capture = audioCapture.value
  if (!capture) return '—'
  const source = capture.captureSource ?? capture.requestedSource
  if (!source) return '—'
  const sourceType = source.sourceType ?? ''
  if (sourceType.includes('process') || sourceType === 'browser_level') {
    return source.processName || (source.processId ? `进程 #${source.processId}` : '—')
  }
  return source.deviceName || source.deviceId || 'Windows 默认播放设备'
})
const audioCaptureActive = computed(() =>
  ['starting', 'capturing', 'stopping'].includes(audioCapture.value?.state ?? ''),
)
const audioLevelPercent = computed(() => levelPercentFromDbfs(audioSources.value?.audio?.lastPeakDbfs))
const audioPolicyHint = computed(
  () => AUDIO_POLICY_OPTIONS.find((option) => option.value === audioPolicyDraft.value)?.hint ?? '',
)
const audioDiagnostics = computed(() => ({
  discovery: audioSources.value?.discovery,
  processLoopback: audioSources.value?.processLoopback,
  tencentMeeting: audioTencent.value,
  browser: audioSources.value?.browser,
  capture: audioCapture.value,
  selection: audioSources.value?.selection,
  lastPlan: audioSources.value?.lastPlan,
  fallbackHistory: audioSources.value?.fallbackHistory,
  warnings: audioSources.value?.warnings,
}))

function applyAudioSources(next: AudioSourcesSnapshot, syncDrafts = true): void {
  audioSources.value = next
  audioSourcesError.value = null
  if (!syncDrafts) return
  audioPolicyDraft.value = next.selection.policy
  if (next.selection.manualSourceId) {
    audioManualSourceId.value = next.selection.manualSourceId
  } else if (!audioManualSourceId.value && next.applications.length > 0) {
    audioManualSourceId.value = next.applications[0]!.sourceId
  }
  if (next.selection.manualDeviceId) {
    audioManualDeviceId.value = next.selection.manualDeviceId
  } else if (!audioManualDeviceId.value) {
    const preferred =
      next.devices.find((device) => device.direction === 'playback' && device.isDefault && device.isAvailable) ??
      next.devices.find((device) => device.direction === 'playback' && device.isAvailable)
    if (preferred) audioManualDeviceId.value = preferred.deviceId
  }
}

async function refreshAudioSources(force = false): Promise<void> {
  if (audioBusy.value) return
  audioBusy.value = 'sources'
  try {
    applyAudioSources(await window.copilot.audioSources(force), true)
  } catch (cause) {
    audioSourcesError.value = errorMessageFromUnknown(cause)
  } finally {
    audioBusy.value = null
  }
}

async function refreshAudioStatus(): Promise<void> {
  if (audioBusy.value) return
  try {
    applyAudioSources(await window.copilot.audioCaptureStatus(), false)
  } catch (cause) {
    audioSourcesError.value = errorMessageFromUnknown(cause)
  }
}

async function scanAudioSources(): Promise<void> {
  if (audioBusy.value) return
  audioBusy.value = 'scan'
  audioNotice.value = null
  try {
    const next = await window.copilot.scanAudioSources()
    applyAudioSources(next, true)
    audioNotice.value = `扫描完成（${next.discovery.durationMs ?? 0} ms）`
  } catch (cause) {
    audioSourcesError.value = errorMessageFromUnknown(cause)
  } finally {
    audioBusy.value = null
  }
}

function buildSelectionRequest(): AudioSelectRequest {
  const request: AudioSelectRequest = { policy: audioPolicyDraft.value }
  if (audioPolicyDraft.value === 'manual_app') request.sourceId = audioManualSourceId.value
  if (audioPolicyDraft.value === 'manual_device') request.deviceId = audioManualDeviceId.value
  return request
}

function validateManualSelection(): boolean {
  if (audioPolicyDraft.value === 'manual_app' && !audioManualSourceId.value) {
    audioNotice.value = '请先选择一个应用音频来源'
    return false
  }
  if (audioPolicyDraft.value === 'manual_device' && !audioManualDeviceId.value) {
    audioNotice.value = '请先选择一个播放设备'
    return false
  }
  return true
}

async function applyAudioSelection(): Promise<void> {
  if (audioBusy.value || !validateManualSelection()) return
  audioBusy.value = 'select'
  audioNotice.value = null
  try {
    const next = await window.copilot.selectAudioSource(buildSelectionRequest())
    applyAudioSources(next, true)
    audioNotice.value = next.selection.requiresRestart
      ? '策略已保存；点击“切换采集模式”应用到当前采集'
      : '策略已保存'
  } catch (cause) {
    audioSourcesError.value = errorMessageFromUnknown(cause)
  } finally {
    audioBusy.value = null
  }
}

async function switchAudioCaptureMode(): Promise<void> {
  if (audioBusy.value || !validateManualSelection()) return
  audioBusy.value = 'switch'
  audioNotice.value = null
  captureError.value = null
  try {
    const next = await window.copilot.switchAudioCapture({
      ...buildSelectionRequest(),
      allowFallback: audioAllowFallback.value,
      mic: { enabled: micEnabled.value },
    })
    applyAudioSources(next, true)
    audioNotice.value = '已按当前策略发起切换，正在启动采集并等待有效音频帧'
    void refreshAudioStatus()
  } catch (cause) {
    audioSourcesError.value = errorMessageFromUnknown(cause)
  } finally {
    audioBusy.value = null
  }
}

async function cancelAnswer(): Promise<void> {
  const requestId = answerView.value?.currentRequestId
  if (!requestId) return
  try {
    await window.copilot.cancelAnswer(requestId)
  } catch (cause) {
    captureError.value = cause instanceof Error ? cause.message : String(cause)
  }
}

async function loadResumes(): Promise<void> {
  try {
    resumes.value = await window.copilot.resumes()
    for (const resume of resumes.value) {
      for (const project of resume.projects) {
        edits.value[project.id] = {
          tech: project.tech_stack.join(', '),
          github: project.github_urls.join(', '),
        }
      }
    }
    resumeError.value = null
  } catch (cause) {
    resumeError.value = cause instanceof Error ? cause.message : String(cause)
  }
}

async function onResumeFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  uploading.value = true
  resumeError.value = null
  try {
    await window.copilot.uploadResume(file.name, await file.arrayBuffer())
    await loadResumes()
  } catch (cause) {
    resumeError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    uploading.value = false
    input.value = ''
  }
}

async function activateResume(id: string): Promise<void> {
  try {
    await window.copilot.activateResume(id)
  } catch (cause) {
    resumeError.value = cause instanceof Error ? cause.message : String(cause)
  }
}

async function deleteResume(id: string): Promise<void> {
  try {
    await window.copilot.deleteResume(id)
    await loadResumes()
  } catch (cause) {
    resumeError.value = cause instanceof Error ? cause.message : String(cause)
  }
}

async function saveProject(project: ResumeProjectRecord): Promise<void> {
  const edit = edits.value[project.id]
  if (!edit) return
  try {
    await window.copilot.updateResumeProject(project.id, {
      tech_stack: edit.tech.split(',').map((item) => item.trim()).filter(Boolean),
      github_urls: edit.github.split(',').map((item) => item.trim()).filter(Boolean),
    })
    await loadResumes()
  } catch (cause) {
    resumeError.value = cause instanceof Error ? cause.message : String(cause)
  }
}

async function reconnect(): Promise<void> {
  try {
    snapshot.value = await window.copilot.reconnect()
    error.value = null
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  }
}

onMounted(async () => {
  unsubscribe = window.copilot.onCoreStatus((status) => {
    const wasConnected = snapshot.value?.core.phase === 'connected'
    if (snapshot.value) {
      snapshot.value.core = status
    }
    if (status.phase === 'connected' && !wasConnected) {
      void statusPoller?.pollNow()
    }
  })
  unsubscribeTranscript = window.copilot.onTranscriptEvent((event) => {
    transcripts.value = [...transcripts.value.slice(-49), event]
  })
  unsubscribeAnswer = window.copilot.onAnswerEvent((event: AnswerEvent) => {
    answerStore.apply(event)
    answerView.value = answerStore.session(event.sessionId)
  })
  unsubscribeSettings = window.copilot.onOverlaySettings((next: OverlaySettings) => {
    applyOverlaySettings(next)
  })
  try {
    await refresh()
  } catch {
    // 首次失败由 StatusPoller 退避重试
  }
  await loadResumes()
  await loadOverlaySettings()
  statusPoller = new StatusPoller(refresh, {
    baseIntervalMs: 2000,
    minFailureDelayMs: 1000,
    maxIntervalMs: 15_000,
  })
  statusPoller.start()
  await refreshAudioSources(false)
  // 状态轮询只读 Core 内存快照（不拉起 sidecar）；发现扫描低频刷新（Core 侧有 3s 缓存）。
  audioStatusTimer = setInterval(() => {
    if (
      activeView.value === 'dashboard' &&
      document.visibilityState === 'visible' &&
      snapshot.value?.core.phase === 'connected'
    ) {
      void refreshAudioStatus()
    }
  }, 600)
  audioSourcesTimer = setInterval(() => {
    if (
      activeView.value === 'dashboard' &&
      document.visibilityState === 'visible' &&
      snapshot.value?.core.phase === 'connected'
    ) {
      void refreshAudioSources(false)
    }
  }, 5000)
})

onUnmounted(() => {
  if (audioSourcesTimer) clearInterval(audioSourcesTimer)
  if (audioStatusTimer) clearInterval(audioStatusTimer)
  audioSourcesTimer = undefined
  audioStatusTimer = undefined
  statusPoller?.stop()
  statusPoller = undefined
  unsubscribe?.()
  unsubscribeAnswer?.()
  unsubscribeTranscript?.()
  unsubscribeSettings?.()
})
</script>

<template>
  <main class="shell">
    <header class="header">
      <div>
        <h1>RealTime Copilot</h1>
        <p class="subtitle">实时面试辅助：采集 / 转写 / 回答事件与悬浮窗</p>
      </div>
      <div class="actions">
        <span class="mode">模式：{{ modeLabel }}</span>
        <button type="button" @click="reconnect">重连</button>
      </div>
    </header>

    <nav class="tabs">
      <button v-for="view in views" :key="view.id" type="button" :class="{ active: activeView === view.id }" @click="activeView = view.id">
        {{ view.label }}
      </button>
    </nav>

    <section v-if="activeView === 'dashboard'" class="cards">
      <article class="card" :data-tone="coreTone">
        <h2>Core 服务</h2>
        <p class="value">{{ coreLabel }}</p>
        <dl>
          <dt>地址</dt>
          <dd>{{ snapshot?.core.url ?? '—' }}</dd>
          <dt>版本</dt>
          <dd>{{ snapshot?.core.serverVersion ?? '—' }}</dd>
          <dt>协议</dt>
          <dd>{{ snapshot?.core.protocol ?? '—' }}</dd>
        </dl>
      </article>

      <article class="card" :data-tone="aiTone">
        <h2>AI 服务</h2>
        <p class="value">{{ aiLabel }}</p>
        <dl>
          <dt>模型</dt>
          <dd>{{ snapshot?.answer.model ?? '—' }}</dd>
          <dt>错误</dt>
          <dd>{{ snapshot?.answer.lastError?.code ?? '—' }}</dd>
        </dl>
      </article>

      <article class="card" :data-tone="audioTone">
        <h2>音频进程</h2>
        <p class="value">{{ audioLabel }}</p>
        <dl>
          <dt>角色连接</dt>
          <dd>{{ Object.keys(snapshot?.audio.roles ?? {}).length === 0 ? '—' : JSON.stringify(snapshot?.audio.roles) }}</dd>
          <dt>状态来源</dt>
          <dd>Core /healthz</dd>
        </dl>
      </article>
    </section>

    <section v-if="activeView === 'resume'" class="resumes">
      <div class="resume-head">
        <h2>简历管理</h2>
        <label class="upload">
          {{ uploading ? '解析中…' : '上传 PDF / DOCX' }}
          <input type="file" accept=".pdf,.docx" :disabled="uploading" @change="onResumeFile" />
        </label>
      </div>
      <p v-if="resumeError" class="resume-error">{{ resumeError }}</p>
      <p v-if="resumes.length === 0" class="empty">还没有简历。上传后会自动提取项目。</p>
      <article v-for="resume in resumes" :key="resume.id" class="resume-card">
        <header>
          <strong>{{ resume.name }}</strong>
          <span class="muted">{{ resume.file_name }} · {{ resume.status }}</span>
          <div class="resume-actions">
            <button type="button" @click="activateResume(resume.id)">设为当前</button>
            <button type="button" class="danger" @click="deleteResume(resume.id)">删除</button>
          </div>
        </header>
        <div v-for="project in resume.projects" :key="project.id" class="project">
          <p class="project-name">{{ project.project_name }}</p>
          <p class="muted">{{ project.source_location }} · 置信度 {{ project.confidence }}</p>
          <label>技术栈 <input v-model="edits[project.id]!.tech" /></label>
          <label>GitHub <input v-model="edits[project.id]!.github" /></label>
          <button type="button" @click="saveProject(project)">保存项目</button>
        </div>
      </article>
    </section>

    <section v-if="activeView !== 'dashboard' && activeView !== 'settings'" class="placeholder">
      <h2>{{ views.find((item) => item.id === activeView)?.label }}</h2>
      <p v-if="activeView === 'github'">GitHub 仓库关联页面将在后续批次接入；当前后端核心已完成。</p>
      <p v-else-if="activeView === 'analysis'">代码分析页面将在后续批次接入；当前后端已完成 Tree/静态分析。</p>
      <p v-else>知识库检索页面将在后续批次接入；当前 FTS5 已完成。</p>
    </section>

    <section v-if="activeView === 'settings' && overlaySettings" class="settings-panel">
      <h2>悬浮窗与快捷键</h2>
      <p v-if="settingsNotice" class="muted">{{ settingsNotice }}</p>
      <label class="setting-row">
        <input
          type="checkbox"
          :checked="overlaySettings.visible"
          @change="updateOverlaySettings({ visible: !overlaySettings.visible })"
        />
        显示悬浮窗
      </label>
      <label class="setting-row">
        <input
          type="checkbox"
          :checked="overlaySettings.contentProtection"
          @change="updateOverlaySettings({ contentProtection: !overlaySettings.contentProtection })"
        />
        屏幕共享内容保护（Windows 使用 SetWindowDisplayAffinity，兼容性因会议软件而异）
      </label>
      <label class="setting-row">
        不透明度 {{ overlaySettings.opacity.toFixed(2) }}
        <input
          type="range"
          :min="OPACITY_MIN"
          :max="OPACITY_MAX"
          step="0.02"
          :value="overlaySettings.opacity"
          @change="updateOverlaySettings({ opacity: Number(($event.target as HTMLInputElement).value) })"
        />
      </label>
      <label class="setting-row">
        字体大小 {{ overlaySettings.fontScale.toFixed(2) }}x
        <input
          type="range"
          :min="FONT_SCALE_MIN"
          :max="FONT_SCALE_MAX"
          step="0.05"
          :value="overlaySettings.fontScale"
          @change="updateOverlaySettings({ fontScale: Number(($event.target as HTMLInputElement).value) })"
        />
      </label>
      <div class="setting-row">
        回答风格：
        <button
          v-for="option in ANSWER_STYLES"
          :key="option.key"
          type="button"
          :class="{ active: option.key === overlaySettings.answerStyle }"
          @click="setOverlayStyle(option.key)"
        >
          {{ option.label }}
        </button>
      </div>
      <h3>全局快捷键（Ctrl+Alt 组合，可自定义）</h3>
      <label v-for="action in OVERLAY_ACTIONS" :key="action" class="setting-row shortcut-row">
        <span>{{ SHORTCUT_LABELS[action] }}</span>
        <input v-model="shortcutDraft[action]" placeholder="例如 CommandOrControl+Alt+O" />
      </label>
      <button type="button" @click="saveShortcuts">保存快捷键</button>
    </section>

    <section v-if="activeView === 'dashboard'" class="capture-panel">
      <div class="panel-head">
        <h2>音频采集与来源管理</h2>
        <span class="badge" :data-tone="captureStateTone(audioCapture?.state)">
          {{ captureStateLabel(audioCapture?.state) }}
        </span>
      </div>

      <div class="audio-summary">
        <div>
          <span class="muted">当前来源</span>
          <strong>{{ audioCaptureSourceName }}</strong>
        </div>
        <div>
          <span class="muted">采集模式</span>
          <strong>{{ audioCaptureModeLabel }}</strong>
        </div>
        <div>
          <span class="muted">最近收到音频</span>
          <strong>{{ audioCapture?.dataReceived ? formatClock(audioCapture?.lastFrameAtMs) : '尚未收到音频帧' }}</strong>
        </div>
      </div>

      <div class="audio-meter-row">
        <span class="muted">实时音量</span>
        <div
          class="audio-meter"
          role="progressbar"
          aria-label="实时音量"
          :aria-valuenow="audioLevelPercent"
          aria-valuemin="0"
          aria-valuemax="100"
        >
          <div class="audio-meter-fill" :style="{ width: audioLevelPercent + '%' }"></div>
        </div>
        <span class="mono">{{ formatDbfs(audioSources?.audio?.lastPeakDbfs) }}</span>
      </div>

      <dl class="audio-facts">
        <dt>采集状态</dt>
        <dd>{{ captureStateLabel(audioCapture?.state) }}（{{ audioCapture?.state || 'idle' }}）</dd>
        <dt>本次已收帧</dt>
        <dd>{{ audioCapture?.framesReceived ?? 0 }}（{{ audioCapture?.dataReceived ? '已收到有效音频帧' : '等待音频数据' }}）</dd>
        <dt>统计（丢帧 / 重复 / 非法）</dt>
        <dd>
          {{ audioSources?.audio?.gaps ?? 0 }} / {{ audioSources?.audio?.duplicates ?? 0 }} /
          {{ audioSources?.audio?.invalid ?? 0 }}
        </dd>
      </dl>

      <p v-if="audioCapture?.error" class="audio-error">
        采集错误（{{ audioCapture.errorCode || 'error' }}）：{{ audioCapture.error }}
      </p>
      <p v-if="audioCapture?.fallback?.used" class="audio-warning">
        已回退：{{ captureModeLabel(audioCapture.fallback.fromMode) }} →
        {{ captureModeLabel(audioCapture.fallback.toMode) }}（{{ audioCapture.fallback.code }}）：
        {{ audioCapture.fallback.reason }}
      </p>

      <div class="audio-policy-row">
        <label>
          采集策略
          <select v-model="audioPolicyDraft" :disabled="!!audioBusy">
            <option v-for="option in AUDIO_POLICY_OPTIONS" :key="option.value" :value="option.value">
              {{ option.label }}
            </option>
          </select>
        </label>
        <label v-if="audioPolicyDraft === 'manual_app'">
          应用
          <select v-model="audioManualSourceId" :disabled="!!audioBusy">
            <option value="" disabled>选择应用</option>
            <option v-for="app in audioApplications" :key="app.sourceId" :value="app.sourceId">
              {{ app.displayName }} · {{ app.processName }}（PID {{ app.processId }}）
              {{ app.isTencentMeeting ? ' · 腾讯会议' : app.isBrowser ? ' · 浏览器级' : '' }}
              {{ app.sessionState === 'active' ? ' · 活跃' : '' }}
            </option>
          </select>
        </label>
        <label v-if="audioPolicyDraft === 'manual_device'">
          播放设备
          <select v-model="audioManualDeviceId" :disabled="!!audioBusy">
            <option value="" disabled>选择设备</option>
            <option v-for="device in audioPlaybackDevices" :key="device.deviceId" :value="device.deviceId">
              {{ device.deviceName }}{{ device.isDefault ? '（默认）' : '' }}
            </option>
          </select>
        </label>
        <label class="inline-check">
          <input v-model="audioAllowFallback" type="checkbox" /> 进程级失败时回退系统回环
        </label>
        <p class="muted">{{ audioPolicyHint }}</p>
      </div>

      <div class="capture-actions">
        <button type="button" :disabled="!!audioBusy" @click="scanAudioSources">
          {{ audioBusy === 'scan' ? '扫描中…' : '扫描 / 重新扫描' }}
        </button>
        <button type="button" :disabled="!!audioBusy" @click="applyAudioSelection">
          {{ audioBusy === 'select' ? '保存中…' : '应用策略' }}
        </button>
        <button type="button" :disabled="!!audioBusy" @click="switchAudioCaptureMode">
          {{ audioBusy === 'switch' ? '切换中…' : '切换采集模式' }}
        </button>
        <button type="button" @click="startCapture">开始采集</button>
        <button type="button" @click="stopCapture">停止采集</button>
        <button type="button" @click="audioDiagnosticsOpen = !audioDiagnosticsOpen">
          {{ audioDiagnosticsOpen ? '收起诊断' : '查看采集诊断' }}
        </button>
      </div>
      <label><input v-model="micEnabled" type="checkbox" /> 同时采集麦克风</label>
      <p v-if="captureError" class="resume-error">{{ captureError }}</p>
      <p v-if="audioSourcesError" class="resume-error">音频来源管理错误：{{ audioSourcesError }}</p>
      <p v-if="audioNotice" class="muted">{{ audioNotice }}</p>
      <div v-if="audioSources?.discovery?.error" class="audio-warning">
        音频发现失败（{{ audioSources.discovery.error.code }}）：{{ audioSources.discovery.error.message }}
        <span v-if="audioSources.discovery.stale">（显示上次结果）</span>
      </div>
      <div v-if="audioSources && !audioSources.processLoopback.supported" class="audio-warning">
        当前系统不支持进程级采集：{{ audioSources.processLoopback.reason || '未知原因' }}。将根据策略使用系统回环。
      </div>

      <div class="audio-source-cards">
        <div class="audio-card" :data-tone="tencentStateTone(audioTencent?.state)">
          <h3>腾讯会议音频源</h3>
          <p>
            <strong>{{ tencentStateLabel(audioTencent?.state) }}</strong>
            <span v-if="audioTencent?.state" class="muted">（{{ audioTencent.state }}）</span>
          </p>
          <ul class="audio-evidence">
            <li>应用进程：{{ audioTencent?.appFound ? `已发现（${audioTencent?.processes?.length ?? 0} 个进程）` : '未发现' }}</li>
            <li>音频会话：{{ audioTencent?.sessionFound ? `已发现（${audioTencent?.sessions?.length ?? 0} 个会话）` : '未发现' }}</li>
            <li>正在产生声音：{{ audioTencent?.audioActive ? '是' : '否' }}</li>
            <li>独立采集条件：{{ audioTencent?.captureAvailable ? '具备' : '不具备' }}</li>
            <li>已启动采集：{{ audioTencent?.capturing ? '是' : '否' }}</li>
            <li>已收到有效音频数据：{{ audioTencent?.dataReceived ? '是' : '否' }}</li>
          </ul>
          <p v-if="audioTencent?.failureReason" class="audio-error">
            失败原因（{{ audioTencent.failureCode || 'error' }}）：{{ audioTencent.failureReason }}
          </p>
          <p v-if="audioTencent?.note" class="muted">{{ audioTencent.note }}</p>
        </div>
        <div class="audio-card">
          <h3>已发现音频来源</h3>
          <p class="muted">播放设备 {{ audioPlaybackDevices.length }} 个 · 音频应用 {{ audioApplications.length }} 个</p>
          <ul class="audio-list">
            <li v-for="app in audioApplications.slice(0, 8)" :key="app.sourceId">
              {{ app.displayName }} · {{ app.processName }}（PID {{ app.processId }}）· {{ app.sessionState }}
              <span v-if="app.isTencentMeeting" class="badge" data-tone="ok">腾讯会议</span>
              <span v-if="app.isBrowser" class="badge" data-tone="warn">浏览器级</span>
            </li>
          </ul>
          <p v-if="audioApplications.length === 0" class="muted">当前没有发现带有音频会话的应用。</p>
          <p v-if="audioSources?.browser?.detected" class="muted">{{ audioSources.browser.note }}</p>
        </div>
      </div>

      <div class="privacy-box">
        <h3>隐私与采集范围</h3>
        <p><strong>当前范围：</strong>{{ audioPrivacy.scope }}</p>
        <p><strong>ASR：</strong>{{ audioPrivacy.asr }}</p>
        <p><strong>停止方式：</strong>{{ audioPrivacy.stop }}</p>
      </div>

      <div v-if="audioDiagnosticsOpen" class="audio-diagnostics">
        <h3>采集诊断（只读，不含音频内容或密钥）</h3>
        <pre>{{ JSON.stringify(audioDiagnostics, null, 2) }}</pre>
      </div>

      <ul class="transcript-list">
        <li v-for="(item, index) in transcripts" :key="index" :data-final="item.isFinal">
          <span class="muted">{{ item.source }} · {{ item.isFinal ? 'final' : 'partial' }}</span>
          {{ item.text }}
        </li>
      </ul>
    </section>

    <section v-if="activeView === 'dashboard'" class="answer-panel">
      <h2>AI 实时回答</h2>
      <p class="muted">状态：{{ answerView?.state ?? 'idle' }}</p>
      <p><strong>问题：</strong>{{ answerView?.requests.get(answerView.currentRequestId ?? '')?.question || '等待问题…' }}</p>
      <pre class="answer-text">{{ answerView?.requests.get(answerView.currentRequestId ?? '')?.text ?? '等待回答…' }}</pre>
      <button type="button" :disabled="!answerView?.currentRequestId" @click="cancelAnswer">停止生成</button>
      <button type="button" @click="answerView = null">清空显示</button>
    </section>

    <section v-if="activeView === 'dashboard' && problems.length > 0" class="problems">
      <h2>需要处理</h2>
      <ul>
        <li v-for="problem in problems" :key="problem">{{ problem }}</li>
      </ul>
    </section>

    <section v-if="activeView === 'dashboard'" class="facts">
      <h2>运行时</h2>
      <dl>
        <dt>应用版本</dt>
        <dd>{{ snapshot?.appVersion ?? '—' }}</dd>
        <dt>runtime.json</dt>
        <dd>{{ snapshot?.runtime.path ?? '—' }}</dd>
        <dt>Core 端口</dt>
        <dd>{{ snapshot?.runtime.port ?? '—' }}</dd>
        <dt>Core 版本</dt>
        <dd>{{ snapshot?.runtime.version ?? '—' }}</dd>
      </dl>
    </section>

    <footer class="footer">
      悬浮窗可在「设置」中显示/隐藏、调整不透明度与字号、自定义全局快捷键并开启内容保护。
    </footer>
  </main>
</template>
