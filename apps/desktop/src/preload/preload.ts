import { contextBridge, ipcRenderer } from 'electron'
import type { AudioSelectRequest, AudioSourcesSnapshot, AudioSwitchRequest } from '../shared/audio'
import type {
  AnswerEvent,
  AnswerLatencyReport,
  CaptureOptions,
  CopilotBridge,
  ResumeProjectPatch,
  ScreenshotLatencyReport,
  TranscriptEvent,
} from '../shared/bridge'
import type { CoreStatus } from '../shared/status'
import type { OverlayCommand, OverlaySettings } from '../shared/overlay'
import type { ScreenshotBridgeEvent, ScreenshotMode, ScreenshotRegion } from '../shared/screenshot'
import type { IpcEventChannel, IpcInvokeChannel } from '../shared/ipc'

/**
 * 运行时白名单必须内联：sandbox 模式下的 preload 不能 require 本地相对模块
 * （否则 Electron 报 `module not found: ../shared/ipc`，导致 window.copilot 整体不可用）。
 * 与 shared/ipc.ts 保持一致，由 preload-whitelist.test.ts 校验双向一致。
 */
const ALLOWED_INVOKE_CHANNELS: ReadonlySet<string> = new Set<string>([
  'copilot:snapshot',
  'copilot:audio',
  'copilot:reconnect',
  'copilot:resumes',
  'copilot:resume-upload',
  'copilot:resume-activate',
  'copilot:resume-delete',
  'copilot:resume-project-update',
  'copilot:capture-start',
  'copilot:capture-stop',
  'copilot:audio-sources',
  'copilot:audio-scan',
  'copilot:audio-select',
  'copilot:audio-status',
  'copilot:audio-switch',
  'copilot:answer-cancel',
  'copilot:overlay-settings',
  'copilot:overlay-settings-update',
  'copilot:answer-regenerate',
  'copilot:answer-latency',
  'copilot:screenshot-capture',
  'copilot:screenshot-cancel',
  'copilot:screenshot-region-submit',
  'copilot:screenshot-region-cancel',
  'copilot:screenshot-save',
  'copilot:screenshot-clear',
  'copilot:screenshot-history-clear',
  'copilot:screenshot-analyze',
  'copilot:screenshot-followup',
  'copilot:screenshot-regenerate',
  'copilot:screenshot-reanalyze',
  'copilot:screenshot-forget',
  'copilot:screenshot-latency',
])

const ALLOWED_EVENT_CHANNELS: ReadonlySet<string> = new Set<string>([
  'copilot:overlay-command',
  'copilot:overlay-settings',
  'copilot:transcript-event',
  'copilot:answer-event',
  'copilot:core-status',
  'copilot:screenshot-event',
])

function isAllowedInvokeChannel(channel: string): channel is IpcInvokeChannel {
  return ALLOWED_INVOKE_CHANNELS.has(channel)
}

function isAllowedEventChannel(channel: string): channel is IpcEventChannel {
  return ALLOWED_EVENT_CHANNELS.has(channel)
}

/** 固定白名单 invoke：任何不在 shared/ipc.ts 白名单内的通道都会被拒绝。 */
function invoke<T>(channel: IpcInvokeChannel, ...args: unknown[]): Promise<T> {
  if (!isAllowedInvokeChannel(channel)) {
    return Promise.reject(new Error(`IPC channel not allowed: ${channel}`))
  }
  return ipcRenderer.invoke(channel, ...args) as Promise<T>
}

/** 固定白名单事件订阅：返回取消函数。 */
function subscribe<T>(channel: IpcEventChannel, listener: (payload: T) => void): () => void {
  if (!isAllowedEventChannel(channel)) {
    throw new Error(`IPC event channel not allowed: ${channel}`)
  }
  const handler = (_event: Electron.IpcRendererEvent, payload: T): void => {
    listener(payload)
  }
  ipcRenderer.on(channel, handler)
  return () => {
    ipcRenderer.removeListener(channel, handler)
  }
}

/**
 * 唯一暴露给渲染进程的接口：固定白名单方法，没有通用 `send`/`invoke`。
 * 通道名与主进程 `registerIpc()` 一一对应。
 */
const bridge: CopilotBridge = {
  snapshot: () => invoke<ReturnType<CopilotBridge['snapshot']> extends Promise<infer T> ? T : never>('copilot:snapshot'),
  audio: () => invoke<Awaited<ReturnType<CopilotBridge['audio']>>>('copilot:audio'),
  reconnect: () => invoke<Awaited<ReturnType<CopilotBridge['reconnect']>>>('copilot:reconnect'),
  resumes: () => invoke<Awaited<ReturnType<CopilotBridge['resumes']>>>('copilot:resumes'),
  uploadResume: (fileName: string, data: ArrayBuffer) =>
    invoke<Awaited<ReturnType<CopilotBridge['uploadResume']>>>('copilot:resume-upload', fileName, data),
  activateResume: (id: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['activateResume']>>>('copilot:resume-activate', id),
  deleteResume: (id: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['deleteResume']>>>('copilot:resume-delete', id),
  updateResumeProject: (id: string, patch: ResumeProjectPatch) =>
    invoke<Awaited<ReturnType<CopilotBridge['updateResumeProject']>>>('copilot:resume-project-update', id, patch),
  startCapture: (options: CaptureOptions) =>
    invoke<Awaited<ReturnType<CopilotBridge['startCapture']>>>('copilot:capture-start', options),
  stopCapture: () => invoke<Awaited<ReturnType<CopilotBridge['stopCapture']>>>('copilot:capture-stop'),
  audioSources: (refresh = false) => invoke<AudioSourcesSnapshot>('copilot:audio-sources', refresh),
  scanAudioSources: () => invoke<AudioSourcesSnapshot>('copilot:audio-scan'),
  selectAudioSource: (payload: AudioSelectRequest) => invoke<AudioSourcesSnapshot>('copilot:audio-select', payload),
  audioCaptureStatus: () => invoke<AudioSourcesSnapshot>('copilot:audio-status'),
  switchAudioCapture: (payload: AudioSwitchRequest = {}) =>
    invoke<AudioSourcesSnapshot>('copilot:audio-switch', payload),
  cancelAnswer: (requestId: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['cancelAnswer']>>>('copilot:answer-cancel', requestId),
  overlaySettings: () =>
    invoke<Awaited<ReturnType<CopilotBridge['overlaySettings']>>>('copilot:overlay-settings'),
  updateOverlaySettings: (patch: Partial<OverlaySettings>) =>
    invoke<Awaited<ReturnType<CopilotBridge['updateOverlaySettings']>>>('copilot:overlay-settings-update', patch),
  regenerateAnswer: (requestId: string, style?: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['regenerateAnswer']>>>('copilot:answer-regenerate', requestId, style),
  reportAnswerLatency: (report: AnswerLatencyReport) =>
    invoke<Awaited<ReturnType<CopilotBridge['reportAnswerLatency']>>>('copilot:answer-latency', report),
  captureScreenshot: (mode: ScreenshotMode) =>
    invoke<Awaited<ReturnType<CopilotBridge['captureScreenshot']>>>('copilot:screenshot-capture', mode),
  cancelScreenshot: (requestId?: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['cancelScreenshot']>>>('copilot:screenshot-cancel', requestId),
  submitRegion: (region: ScreenshotRegion) =>
    invoke<Awaited<ReturnType<CopilotBridge['submitRegion']>>>('copilot:screenshot-region-submit', region),
  cancelRegion: () => invoke<Awaited<ReturnType<CopilotBridge['cancelRegion']>>>('copilot:screenshot-region-cancel'),
  screenshotFollowUp: (requestId: string, question: string, style?: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['screenshotFollowUp']>>>('copilot:screenshot-followup', requestId, question, style),
  screenshotRegenerate: (requestId: string, style?: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['screenshotRegenerate']>>>('copilot:screenshot-regenerate', requestId, style),
  reanalyzeScreenshot: (requestId: string, style?: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['reanalyzeScreenshot']>>>('copilot:screenshot-reanalyze', requestId, style),
  forgetScreenshot: (requestId: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['forgetScreenshot']>>>('copilot:screenshot-forget', requestId),
  saveScreenshot: (requestId: string) =>
    invoke<Awaited<ReturnType<CopilotBridge['saveScreenshot']>>>('copilot:screenshot-save', requestId),
  clearScreenshotHistory: () =>
    invoke<Awaited<ReturnType<CopilotBridge['clearScreenshotHistory']>>>('copilot:screenshot-history-clear'),
  reportScreenshotLatency: (report: ScreenshotLatencyReport) =>
    invoke<Awaited<ReturnType<CopilotBridge['reportScreenshotLatency']>>>('copilot:screenshot-latency', report),
  onOverlayCommand: (listener: (command: OverlayCommand) => void) =>
    subscribe('copilot:overlay-command', listener),
  onOverlaySettings: (listener: (settings: OverlaySettings) => void) =>
    subscribe('copilot:overlay-settings', listener),
  onTranscriptEvent: (listener: (event: TranscriptEvent) => void) =>
    subscribe('copilot:transcript-event', listener),
  onAnswerEvent: (listener: (event: AnswerEvent) => void) =>
    subscribe('copilot:answer-event', listener),
  onScreenshotEvent: (listener: (event: ScreenshotBridgeEvent) => void) =>
    subscribe('copilot:screenshot-event', listener),
  onCoreStatus: (listener: (status: CoreStatus) => void) =>
    subscribe('copilot:core-status', listener),
}

contextBridge.exposeInMainWorld('copilot', bridge)
