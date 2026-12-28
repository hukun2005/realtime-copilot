import { app, BrowserWindow, desktopCapturer, dialog, globalShortcut, ipcMain, net, protocol, screen } from 'electron'
import { randomUUID } from 'node:crypto'
import { copyFileSync, mkdirSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { join, normalize, sep } from 'node:path'
import { pathToFileURL } from 'node:url'
import type { AnswerStatus, AudioStatus, CoreStatus, DesktopSnapshot, RuntimeSummary } from '../shared/status'
import type { AudioSelectRequest, AudioSourcesSnapshot, AudioSwitchRequest } from '../shared/audio'
import type {
  AnswerEvent,
  AnswerLatencyReport,
  CaptureOptions,
  ResumeProjectPatch,
  ResumeProjectRecord,
  ResumeRecord,
  ScreenshotLatencyReport,
  TranscriptEvent,
} from '../shared/bridge'
import type { OverlayAction, OverlayCommand, OverlaySettings } from '../shared/overlay'
import {
  SCREENSHOT_CAPTURE_TIMEOUT_MS,
  SCREENSHOT_REGION_TIMEOUT_MS,
  SCREENSHOT_TEMP_MAX_AGE_MS,
  isScreenshotMode,
  screenshotErrorMessage,
  type ScreenshotBridgeEvent,
  type ScreenshotCapture,
  type ScreenshotCoreEvent,
  type ScreenshotDesktopEvent,
  type ScreenshotDisplay,
  type ScreenshotMode,
  type ScreenshotRegion,
} from '../shared/screenshot'
import { CoreConnection } from './core-connection'
import {
  ScreenshotCancelledError,
  ScreenshotCaptureService,
  ScreenshotError,
  type ScreenshotCaptureDeps,
} from './screenshot-capture'
import { readRuntimeFile, resolveRuntimePath, type RuntimeFile } from './runtime-file'
import { OverlaySettingsStore } from './overlay-settings'
import { registerOverlayShortcuts, type ShortcutFailure } from './shortcut-registry'
import {
  createBoundsStore,
  restoreOverlayBounds,
  type BoundsStore,
  type DisplayArea,
} from './window-bounds'

/**
 * 渲染进程使用 `copilot://app/` 而不是 `file://`：
 * 自定义标准协议有真实 origin，`script-src 'self'` 才有意义，也避开 file:// 的 CSP 歧义。
 */
protocol.registerSchemesAsPrivileged([
  {
    scheme: 'copilot',
    privileges: { standard: true, secure: true, supportFetchAPI: true, stream: true },
  },
])

const RENDERER_ORIGIN = 'copilot://app/'
const isSmokeRun = process.argv.includes('--smoke')
const SMOKE_TIMEOUT_MS = 12_000
const connection = new CoreConnection()
let mainWindow: BrowserWindow | null = null
let overlayWindow: BrowserWindow | null = null
let settingsStore: OverlaySettingsStore | null = null
let boundsStore: BoundsStore | null = null
let boundsTimer: NodeJS.Timeout | null = null
let disposeShortcuts: (() => void) | null = null
let pendingShortcutFailures: ShortcutFailure[] = []
let runtime: RuntimeFile | null = null
let rendererLoaded = false
let smokeFinished = false
let isQuitting = false
let unsubscribeAnswer: (() => void) | null = null
let unsubscribeScreenshot: (() => void) | null = null
let screenshotService: ScreenshotCaptureService | null = null
const activeScreenshots = new Map<string, { controller: AbortController; mode: ScreenshotMode; triggeredAt: number }>()
/** 最近截图的内存图片副本（有界 8 条，仅用于“重新分析”，退出/清除时释放，不落盘）。 */
const capturedScreenshots = new Map<string, { capture: ScreenshotCapture; mode: ScreenshotMode }>()
const MAX_RETAINED_CAPTURES = 8
const SCREENSHOT_TEMP_CLEANUP_INTERVAL_MS = 60 * 60 * 1000
let screenshotCleanupTimer: NodeJS.Timeout | null = null
const trackedScreenshots = new Set<string>()
const MAX_TRACKED_SCREENSHOTS = 64
const MAX_CONCURRENT_SCREENSHOTS = 3
let pendingRegion: {
  window: BrowserWindow
  displayId: number
  finish: (region: ScreenshotRegion | null) => void
  timer: NodeJS.Timeout
} | null = null

function summarizeRuntime(): RuntimeSummary {
  return {
    found: runtime !== null,
    path: resolveRuntimePath(),
    wsUrl: runtime?.wsUrl ?? null,
    mode: runtime?.mode ?? null,
    port: runtime?.port ?? null,
    version: runtime?.version ?? null,
  }
}

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

/** 通过 Core 的 /healthz 读取当前连接角色，用于展示音频进程状态。 */
async function readAudioStatus(): Promise<AudioStatus> {
  if (!runtime) {
    return { connected: false, roles: {}, error: 'runtime.json not found' }
  }
  try {
    const response = await fetch(`http://127.0.0.1:${runtime.port}/healthz`, {
      signal: AbortSignal.timeout(1500),
    })
    if (!response.ok) {
      return { connected: false, roles: {}, error: `healthz returned ${response.status}` }
    }
    const body = (await response.json()) as { roles?: Record<string, number> }
    return { connected: true, roles: body.roles ?? {}, error: null }
  } catch (error) {
    return { connected: false, roles: {}, error: describe(error) }
  }
}

async function readAnswerStatus(): Promise<AnswerStatus> {
  if (!runtime) {
    return { configured: false, state: 'NOT_CONFIGURED', model: null, lastError: null, error: 'runtime.json not found' }
  }
  try {
    const headers = { 'X-Copilot-Token': runtime.token }
    const response = await fetch(`http://127.0.0.1:${runtime.port}/api/answer/status`, {
      headers,
      signal: AbortSignal.timeout(1500),
    })
    if (!response.ok) {
      return { configured: false, state: 'UNKNOWN', model: null, lastError: null, error: `status ${response.status}` }
    }
    const body = (await response.json()) as Omit<AnswerStatus, 'error'>
    return { ...body, error: null }
  } catch (error) {
    return { configured: false, state: 'UNKNOWN', model: null, lastError: null, error: describe(error) }
  }
}

async function snapshot(): Promise<DesktopSnapshot> {
  return {
    core: connection.getStatus(),
    runtime: summarizeRuntime(),
    audio: await readAudioStatus(),
    answer: await readAnswerStatus(),
    appVersion: app.getVersion(),
  }
}

function rendererDirectory(): string {
  return join(__dirname, '..', 'renderer')
}

/** 把 `copilot://app/<path>` 映射到打包后的渲染产物；越界路径一律 403。 */
function registerRendererProtocol(): void {
  const root = normalize(rendererDirectory()) + sep
  protocol.handle('copilot', (request) => {
    const url = new URL(request.url)
    const relative = decodeURIComponent(url.pathname).replace(/^\/+/, '')
    const target = normalize(join(root, relative === '' ? 'index.html' : relative))
    if (!target.startsWith(root)) {
      return new Response('forbidden', { status: 403 })
    }
    return net.fetch(pathToFileURL(target).toString())
  })
}

async function coreFetch(path: string, init: RequestInit = {}): Promise<Response> {
  if (!runtime) {
    throw new Error('runtime.json not found')
  }
  const headers = new Headers(init.headers)
  headers.set('X-Copilot-Token', runtime.token)
  return fetch(`http://127.0.0.1:${runtime.port}${path}`, { ...init, headers })
}

async function coreApi<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await coreFetch(path, init)
  if (!response.ok) {
    throw new Error(`Core API ${path} returned ${response.status}`)
  }
  return (await response.json()) as T
}

async function listResumes(): Promise<ResumeRecord[]> {
  return coreApi<ResumeRecord[]>('/api/resumes')
}

async function uploadResume(fileName: string, data: ArrayBuffer): Promise<ResumeRecord> {
  const form = new FormData()
  form.set('file', new Blob([data]), fileName)
  return coreApi<ResumeRecord>('/api/resumes', { method: 'POST', body: form })
}

async function activateResume(id: string): Promise<void> {
  await coreApi(`/api/resumes/${encodeURIComponent(id)}/activate`, { method: 'POST' })
}

async function deleteResume(id: string): Promise<void> {
  await coreApi(`/api/resumes/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

async function cancelAnswer(requestId: string): Promise<boolean> {
  // V2 Core：POST /api/answers/{id}/cancel；旧 Core（PR #48 基线）：POST /api/answers/cancel。
  const first = await coreFetch(`/api/answers/${encodeURIComponent(requestId)}/cancel`, { method: 'POST' })
  if (first.status !== 404) {
    if (!first.ok) {
      throw new Error(`Core API cancel returned ${first.status}`)
    }
    const body = (await first.json()) as { cancelled: boolean }
    return body.cancelled
  }
  const legacy = await coreApi<{ cancelled: boolean }>('/api/answers/cancel', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ requestId }),
  })
  return legacy.cancelled
}

async function regenerateAnswer(requestId: string, style?: string): Promise<{ requestId: string }> {
  const payload = style ? { style } : {}
  return coreApi<{ requestId: string }>(`/api/answers/${encodeURIComponent(requestId)}/regenerate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

async function reportAnswerLatency(report: AnswerLatencyReport): Promise<void> {
  await coreApi<{ recorded: boolean }>('/api/latency/client', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(report),
  })
}

async function audioCorePost<T>(path: string, payload: unknown): Promise<T> {
  const response = await coreFetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload ?? {}),
  })
  if (!response.ok) {
    let message = `Core API ${path} returned ${response.status}`
    try {
      const body = (await response.json()) as { detail?: unknown }
      const detail = body?.detail
      if (typeof detail === 'string') {
        message = detail
      } else if (detail && typeof detail === 'object') {
        const record = detail as Record<string, unknown>
        const text =
          typeof record.message === 'string'
            ? record.message
            : typeof record.code === 'string'
              ? record.code
              : ''
        if (text) message = text
      }
    } catch {
      // 响应体不是 JSON 时使用 HTTP 状态信息。
    }
    throw new Error(message)
  }
  return (await response.json()) as T
}

async function getAudioSources(refresh = false): Promise<AudioSourcesSnapshot> {
  return coreApi<AudioSourcesSnapshot>(`/api/audio/sources${refresh ? '?refresh=true' : ''}`)
}

async function scanAudioSources(): Promise<AudioSourcesSnapshot> {
  return coreApi<AudioSourcesSnapshot>('/api/audio/scan', { method: 'POST' })
}

async function selectAudioSource(payload: AudioSelectRequest): Promise<AudioSourcesSnapshot> {
  return audioCorePost<AudioSourcesSnapshot>('/api/audio/select', payload)
}

async function getAudioCaptureStatus(): Promise<AudioSourcesSnapshot> {
  return coreApi<AudioSourcesSnapshot>('/api/audio/status')
}

async function switchAudioCapture(payload: AudioSwitchRequest = {}): Promise<AudioSourcesSnapshot> {
  return audioCorePost<AudioSourcesSnapshot>('/api/audio/switch', payload)
}

async function screenshotCoreAction<T>(path: string, payload: unknown): Promise<T> {
  const response = await coreFetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!response.ok) {
    const info = await readScreenshotCoreError(response)
    throw new Error(info.message)
  }
  return (await response.json()) as T
}

async function screenshotFollowUp(requestId: string, question: string, style?: string): Promise<{ requestId: string }> {
  const payload: Record<string, unknown> = { question }
  if (style) payload.style = style
  const result = await screenshotCoreAction<{ requestId: string }>(
    `/api/screenshot/${encodeURIComponent(requestId)}/follow-up`,
    payload,
  )
  trackScreenshotRequest(result.requestId)
  return result
}

async function screenshotRegenerate(requestId: string, style?: string): Promise<{ requestId: string }> {
  const payload: Record<string, unknown> = {}
  if (style) payload.style = style
  const result = await screenshotCoreAction<{ requestId: string }>(
    `/api/screenshot/${encodeURIComponent(requestId)}/regenerate`,
    payload,
  )
  trackScreenshotRequest(result.requestId)
  return result
}

async function reportScreenshotLatency(report: ScreenshotLatencyReport): Promise<{ recorded: boolean }> {
  return screenshotCoreAction<{ recorded: boolean }>('/api/screenshot/latency/client', report)
}

async function updateResumeProject(id: string, patch: ResumeProjectPatch): Promise<ResumeProjectRecord> {
  return coreApi<ResumeProjectRecord>(`/api/resume-projects/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  })
}

// ---------------------------------------------------------------------------
// V2.2 截图采集：临时目录、区域选择窗口、状态事件与快捷键入口
// ---------------------------------------------------------------------------

function screenshotTempDirectory(): string {
  return join(app.getPath('temp'), 'realtime-copilot', 'screenshots')
}

function cleanupExpiredScreenshots(now = Date.now()): number {
  const directory = screenshotTempDirectory()
  let removed = 0
  try {
    for (const name of readdirSync(directory)) {
      const file = join(directory, name)
      try {
        if (now - statSync(file).mtimeMs > SCREENSHOT_TEMP_MAX_AGE_MS) {
          rmSync(file, { force: true })
          removed += 1
        }
      } catch {
        // 忽略单个过期临时文件清理失败，不阻断启动
      }
    }
  } catch {
    return removed
  }
  return removed
}

function clearScreenshotTempFiles(): number {
  const directory = screenshotTempDirectory()
  let removed = 0
  try {
    for (const name of readdirSync(directory)) {
      try {
        rmSync(join(directory, name), { force: true })
        removed += 1
      } catch {
        // ignore
      }
    }
  } catch {
    return removed
  }
  return removed
}

async function storeScreenshotTemp(data: Buffer, extension: string): Promise<string> {
  const directory = screenshotTempDirectory()
  mkdirSync(directory, { recursive: true })
  const target = join(directory, `shot_${randomUUID().replace(/-/g, '')}.${extension === 'jpg' ? 'jpg' : 'png'}`)
  writeFileSync(target, data, { mode: 0o600 })
  return target
}

function toScreenshotDisplays(): ScreenshotDisplay[] {
  const primaryId = screen.getPrimaryDisplay().id
  return screen.getAllDisplays().map((display) => ({
    id: display.id,
    x: display.bounds.x,
    y: display.bounds.y,
    width: display.bounds.width,
    height: display.bounds.height,
    scaleFactor: display.scaleFactor,
    primary: display.id === primaryId,
    label: display.label,
  }))
}

function emitScreenshotEvent(event: ScreenshotBridgeEvent): void {
  broadcast('copilot:screenshot-event', event)
}

function trackScreenshotRequest(requestId: string): void {
  if (trackedScreenshots.has(requestId)) return
  trackedScreenshots.add(requestId)
  while (trackedScreenshots.size > MAX_TRACKED_SCREENSHOTS) {
    const oldest = trackedScreenshots.values().next().value
    if (oldest === undefined) break
    trackedScreenshots.delete(oldest)
  }
}

function settleScreenshotRequest(requestId: string): void {
  trackedScreenshots.delete(requestId)
}

function buildCoreScreenshotEvent(
  type: ScreenshotCoreEvent['type'],
  requestId: string,
  payload: ScreenshotCoreEvent['payload'],
): ScreenshotCoreEvent {
  return {
    v: 1,
    type,
    eventId: `evt_${randomUUID().replace(/-/g, '')}`,
    requestId,
    ts: Date.now(),
    payload,
  } as ScreenshotCoreEvent
}

function emitCoreScreenshotFailed(requestId: string, code: string, message: string, retryable: boolean): void {
  emitScreenshotEvent(
    buildCoreScreenshotEvent('screenshot.failed', requestId, {
      code: code.slice(0, 64),
      message: (message || screenshotErrorMessage(code)).slice(0, 500),
      retryable,
    }),
  )
}

function emitCoreScreenshotCancelled(requestId: string, reason = 'cancelled'): void {
  emitScreenshotEvent(
    buildCoreScreenshotEvent('screenshot.cancelled', requestId, {
      reason: reason.slice(0, 128),
    }),
  )
}

async function readScreenshotCoreError(response: Response): Promise<{
  code: string
  message: string
  retryable: boolean
}> {
  const fallbackCode = response.status === 429 ? 'screenshot_busy' : 'core_service_error'
  let code = fallbackCode
  let message = screenshotErrorMessage(code)
  try {
    const body = (await response.json()) as { detail?: unknown }
    const detail = body?.detail
    if (detail && typeof detail === 'object') {
      const record = detail as { code?: unknown; message?: unknown }
      if (typeof record.code === 'string' && record.code.trim()) code = record.code
      if (typeof record.message === 'string' && record.message.trim()) message = record.message
    } else if (typeof detail === 'string' && detail.trim()) {
      code = detail
    }
  } catch {
    // 忽略响应体解析失败，使用状态码兜底提示
  }
  return {
    code,
    message: message || screenshotErrorMessage(code),
    retryable: response.status >= 500 || response.status === 429,
  }
}

function rememberScreenshotCapture(requestId: string, mode: ScreenshotMode, capture: ScreenshotCapture): void {
  capturedScreenshots.delete(requestId)
  capturedScreenshots.set(requestId, { capture, mode })
  while (capturedScreenshots.size > MAX_RETAINED_CAPTURES) {
    const oldest = capturedScreenshots.keys().next().value
    if (oldest === undefined) break
    capturedScreenshots.delete(oldest)
  }
}

async function saveScreenshot(requestId: string): Promise<{ saved: boolean; path?: string }> {
  const retained = capturedScreenshots.get(requestId)
  const image = retained?.capture.images[0]
  if (!retained || !image) {
    throw new Error('截图内容已清除，请重新截图后再保存')
  }
  const extension = image.dataUrl.startsWith('data:image/jpeg') ? 'jpg' : image.dataUrl.startsWith('data:image/webp') ? 'webp' : 'png'
  const defaultName = `realtime-copilot-${Date.now()}.${extension}`
  const options = {
    title: '保存截图',
    defaultPath: join(app.getPath('pictures'), defaultName),
    filters: [{ name: '图片', extensions: ['png', 'jpg', 'webp'] }],
  }
  const result =
    overlayWindow && !overlayWindow.isDestroyed()
      ? await dialog.showSaveDialog(overlayWindow, options)
      : await dialog.showSaveDialog(options)
  if (result.canceled || !result.filePath) {
    return { saved: false }
  }
  const match = /^data:image\/(?:png|jpeg|jpg|webp);base64,(.*)$/.exec(image.dataUrl)
  try {
    if (match) {
      writeFileSync(result.filePath, Buffer.from(match[1] ?? '', 'base64'), { mode: 0o600 })
    } else if (image.tempPath) {
      copyFileSync(image.tempPath, result.filePath)
    } else {
      throw new Error('no image data')
    }
  } catch {
    throw new Error('保存截图失败，请检查目标目录权限')
  }
  return { saved: true, path: result.filePath }
}

async function clearScreenshotHistory(): Promise<{ cleared: number; tempRemoved: number }> {
  let cleared = 0
  try {
    if (runtime) {
      const response = await coreFetch('/api/screenshot/history', {
        method: 'DELETE',
        signal: AbortSignal.timeout(2000),
      })
      if (response.ok) {
        const body = (await response.json()) as { cleared?: number }
        cleared = typeof body.cleared === 'number' ? body.cleared : 0
      }
    }
  } catch {
    // Core 不可用时仍清理本地内存副本与临时文件
  }
  capturedScreenshots.clear()
  const tempRemoved = clearScreenshotTempFiles()
  return { cleared, tempRemoved }
}

async function reanalyzeScreenshot(requestId: string, style?: string): Promise<{ requestId: string }> {
  const retained = capturedScreenshots.get(requestId)
  if (!retained) {
    throw new Error('截图内容已清除，请重新截图')
  }
  const nextId = `req_${randomUUID().replace(/-/g, '')}`
  const nextCapture: ScreenshotCapture = { ...retained.capture, requestId: nextId }
  rememberScreenshotCapture(nextId, retained.mode, nextCapture)
  const now = Date.now()
  emitScreenshotEvent({ type: 'capture.started', requestId: nextId, mode: retained.mode, ts: now })
  emitScreenshotEvent({ type: 'capture.completed', requestId: nextId, mode: retained.mode, capture: nextCapture, ts: now })
  void analyzeCaptureOnCore(nextId, retained.mode, nextCapture, now, style)
  return { requestId: nextId }
}

async function analyzeCaptureOnCore(
  requestId: string,
  mode: ScreenshotMode,
  capture: ScreenshotCapture,
  triggeredAt: number,
  style?: string,
): Promise<void> {
  trackScreenshotRequest(requestId)
  try {
    const response = await coreFetch('/api/screenshot/analyze', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        requestId,
        mode,
        triggeredAt,
        capturedAt: capture.capturedAt,
        ...(style ? { style } : {}),
        images: capture.images.map((image) => ({
          imageId: image.id,
          dataUrl: image.dataUrl,
          width: image.width,
          height: image.height,
        })),
      }),
    })
    if (!response.ok) {
      const info = await readScreenshotCoreError(response)
      settleScreenshotRequest(requestId)
      emitCoreScreenshotFailed(requestId, info.code, info.message, info.retryable)
    }
  } catch {
    settleScreenshotRequest(requestId)
    emitCoreScreenshotFailed(requestId, 'core_unavailable', screenshotErrorMessage('core_unavailable'), true)
  }
}

async function cancelCoreScreenshot(requestId: string, reason = 'user_cancelled'): Promise<boolean> {
  try {
    const response = await coreFetch(`/api/screenshot/${encodeURIComponent(requestId)}/cancel`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason }),
      signal: AbortSignal.timeout(1500),
    })
    if (!response.ok) return false
    const body = (await response.json()) as { cancelled?: boolean }
    return body.cancelled === true
  } catch {
    return false
  }
}

function closePendingRegion(region: ScreenshotRegion | null): void {
  const pending = pendingRegion
  if (!pending) return
  pendingRegion = null
  clearTimeout(pending.timer)
  if (!pending.window.isDestroyed()) {
    pending.window.close()
  }
  pending.finish(region)
}

function openRegionSelector(display: ScreenshotDisplay, signal: AbortSignal): Promise<ScreenshotRegion | null> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve(null)
      return
    }
    if (pendingRegion) closePendingRegion(null)
    const window = new BrowserWindow({
      x: display.x,
      y: display.y,
      width: display.width,
      height: display.height,
      show: false,
      frame: false,
      transparent: true,
      backgroundColor: '#00000000',
      alwaysOnTop: true,
      skipTaskbar: true,
      resizable: false,
      movable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      title: 'RealTime Copilot Region Select',
      webPreferences: {
        preload: join(__dirname, '..', 'preload', 'preload.js'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    })
    window.setAlwaysOnTop(true, 'screen-saver')
    window.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true })
    const timer = setTimeout(() => {
      if (pendingRegion?.window === window) closePendingRegion(null)
    }, SCREENSHOT_REGION_TIMEOUT_MS)
    const onAbort = (): void => {
      if (pendingRegion?.window === window) closePendingRegion(null)
    }
    signal.addEventListener('abort', onAbort, { once: true })
    pendingRegion = {
      window,
      displayId: display.id,
      timer,
      finish: (region) => {
        signal.removeEventListener('abort', onAbort)
        resolve(region)
      },
    }
    window.on('closed', () => {
      if (pendingRegion?.window === window) {
        const pending = pendingRegion
        pendingRegion = null
        clearTimeout(pending.timer)
        pending.finish(null)
      }
    })
    void window.loadURL(`${RENDERER_ORIGIN}region.html?displayId=${display.id}`)
    window.once('ready-to-show', () => {
      if (!window.isDestroyed()) {
        window.show()
        window.focus()
      }
    })
  })
}

function getScreenshotService(): ScreenshotCaptureService {
  if (screenshotService) return screenshotService
  const deps: ScreenshotCaptureDeps = {
    listDisplays: () => toScreenshotDisplays(),
    cursorPoint: () => screen.getCursorScreenPoint(),
    getSources: async ({ width, height }) => {
      const sources = await desktopCapturer.getSources({
        types: ['screen'],
        thumbnailSize: { width, height },
      })
      return sources.map((source) => ({
        id: source.id,
        display_id: source.display_id,
        thumbnail: source.thumbnail,
      }))
    },
    selectRegion: (display, signal) => openRegionSelector(display, signal),
    storeTemp: storeScreenshotTemp,
    now: () => Date.now(),
    newId: () => `req_${randomUUID().replace(/-/g, '')}`,
  }
  screenshotService = new ScreenshotCaptureService(deps)
  return screenshotService
}

function startScreenshotCapture(modeInput: ScreenshotMode): { requestId: string } {
  const mode: ScreenshotMode = isScreenshotMode(modeInput)
    ? modeInput
    : (settingsStore?.get().screenshotMode ?? 'region')
  const requestId = `req_${randomUUID().replace(/-/g, '')}`
  const startedAt = Date.now()
  emitScreenshotEvent({ type: 'capture.started', requestId, mode, ts: startedAt })
  if (activeScreenshots.size >= MAX_CONCURRENT_SCREENSHOTS) {
    emitScreenshotEvent({
      type: 'capture.failed',
      requestId,
      code: 'capture_busy',
      message: screenshotErrorMessage('capture_busy'),
      ts: Date.now(),
    })
    return { requestId }
  }
  const controller = new AbortController()
  activeScreenshots.set(requestId, { controller, mode, triggeredAt: startedAt })
  let timedOut = false
  const timeoutMs = mode === 'region' ? SCREENSHOT_REGION_TIMEOUT_MS + 5000 : SCREENSHOT_CAPTURE_TIMEOUT_MS
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeoutMs)
  emitScreenshotEvent({ type: 'capture.state', requestId, state: 'capturing', ts: Date.now() })
  void (async () => {
    try {
      const capture = await getScreenshotService().capture(mode, controller.signal, requestId)
      rememberScreenshotCapture(requestId, mode, capture)
      emitScreenshotEvent({ type: 'capture.completed', requestId, mode, capture, ts: Date.now() })
      void analyzeCaptureOnCore(requestId, mode, capture, startedAt)
    } catch (error) {
      if (error instanceof ScreenshotCancelledError || controller.signal.aborted) {
        if (timedOut) {
          emitScreenshotEvent({
            type: 'capture.failed',
            requestId,
            code: 'timeout',
            message: screenshotErrorMessage('timeout'),
            ts: Date.now(),
          })
        } else {
          emitScreenshotEvent({ type: 'capture.cancelled', requestId, reason: 'cancelled', ts: Date.now() })
        }
      } else if (error instanceof ScreenshotError) {
        emitScreenshotEvent({
          type: 'capture.failed',
          requestId,
          code: error.code,
          message: error.message || screenshotErrorMessage(error.code),
          ts: Date.now(),
        })
      } else {
        emitScreenshotEvent({
          type: 'capture.failed',
          requestId,
          code: 'capture_failed',
          message: screenshotErrorMessage('capture_failed'),
          ts: Date.now(),
        })
      }
    } finally {
      clearTimeout(timer)
      activeScreenshots.delete(requestId)
    }
  })()
  return { requestId }
}

async function cancelScreenshot(requestId?: string): Promise<boolean> {
  let cancelled = false
  if (requestId) {
    const task = activeScreenshots.get(requestId)
    if (task) {
      task.controller.abort()
      cancelled = true
    }
  } else {
    for (const task of activeScreenshots.values()) {
      task.controller.abort()
      cancelled = true
    }
    if (pendingRegion) {
      closePendingRegion(null)
      cancelled = true
    }
  }
  const coreTargets = requestId ? [requestId] : [...trackedScreenshots]
  for (const id of coreTargets) {
    if (await cancelCoreScreenshot(id)) {
      cancelled = true
      settleScreenshotRequest(id)
      if (connection.getStatus().phase !== 'connected') {
        emitCoreScreenshotCancelled(id, 'user_cancelled')
      }
    }
  }
  return cancelled
}

function createWindow(): BrowserWindow {
  const window = new BrowserWindow({
    width: 760,
    height: 600,
    show: !isSmokeRun,
    title: 'RealTime Copilot',
    backgroundColor: '#101114',
    webPreferences: {
      preload: join(__dirname, '..', 'preload', 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })
  void window.loadURL(RENDERER_ORIGIN + 'index.html')
  return window
}

function displayAreas(): DisplayArea[] {
  return screen.getAllDisplays().map((display) => display.workArea)
}

function primaryDisplayIndex(areas: DisplayArea[]): number {
  const primary = screen.getPrimaryDisplay().workArea
  const index = areas.findIndex((area) => area.x === primary.x && area.y === primary.y)
  return Math.max(0, index)
}

/** 多显示器/DPI/分辨率变化后，保证悬浮窗仍落在某个可见工作区内。 */
function ensureOverlayVisible(): void {
  if (!overlayWindow || overlayWindow.isDestroyed()) return
  const areas = displayAreas()
  const current = overlayWindow.getBounds()
  const next = restoreOverlayBounds(current, areas, primaryDisplayIndex(areas))
  if (
    next.x !== current.x ||
    next.y !== current.y ||
    next.width !== current.width ||
    next.height !== current.height
  ) {
    overlayWindow.setBounds(next)
    boundsStore?.save(next)
  }
}

function schedulePersistBounds(window: BrowserWindow): void {
  if (boundsTimer) clearTimeout(boundsTimer)
  boundsTimer = setTimeout(() => {
    boundsTimer = null
    if (window.isDestroyed() || window.isMinimized() || !window.isVisible()) return
    boundsStore?.save(window.getBounds())
  }, 400)
}

function createOverlayWindow(): BrowserWindow {
  const areas = displayAreas()
  const bounds = restoreOverlayBounds(boundsStore?.load() ?? null, areas, primaryDisplayIndex(areas))
  const window = new BrowserWindow({
    ...bounds,
    show: false,
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',
    alwaysOnTop: true,
    skipTaskbar: true,
    resizable: true,
    minWidth: 360,
    minHeight: 340,
    title: 'RealTime Copilot Overlay',
    webPreferences: {
      preload: join(__dirname, '..', 'preload', 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })
  window.setAlwaysOnTop(true, 'screen-saver')
  window.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true })
  void window.loadURL(RENDERER_ORIGIN + 'overlay.html')
  window.on('moved', () => schedulePersistBounds(window))
  window.on('resized', () => schedulePersistBounds(window))
  window.on('close', (event) => {
    if (isQuitting) return
    event.preventDefault()
    if (!window.isDestroyed() && !window.isMinimized()) {
      boundsStore?.save(window.getBounds())
    }
    window.hide()
    if (settingsStore) {
      applyOverlaySettings(settingsStore.update({ visible: false }))
    }
  })
  return window
}

function broadcast(channel: string, payload: unknown): void {
  for (const window of [mainWindow, overlayWindow]) {
    if (window && !window.isDestroyed()) {
      window.webContents.send(channel, payload)
    }
  }
}

function applyOverlaySettings(settings: OverlaySettings): void {
  if (overlayWindow && !overlayWindow.isDestroyed()) {
    overlayWindow.setOpacity(settings.opacity)
    overlayWindow.setContentProtection(settings.contentProtection)
    if (settings.visible) {
      overlayWindow.showInactive()
    } else {
      overlayWindow.hide()
    }
    overlayWindow.webContents.send('copilot:overlay-settings', settings)
  }
  if (mainWindow && !mainWindow.isDestroyed()) {
    // 主窗口同样启用内容保护，避免共享屏幕时暴露简历/问答内容。
    mainWindow.setContentProtection(settings.contentProtection)
    mainWindow.webContents.send('copilot:overlay-settings', settings)
  }
}

function applyShortcuts(settings: OverlaySettings): void {
  if (!settingsStore) return
  disposeShortcuts?.()
  disposeShortcuts = null
  const sendAction = (action: OverlayAction): void => {
    broadcast('copilot:overlay-command', { kind: 'action', action } satisfies OverlayCommand)
  }
  const registration = registerOverlayShortcuts(globalShortcut, settings.shortcuts, {
    toggle: () => {
      if (!settingsStore) return
      applyOverlaySettings(settingsStore.update({ visible: !settingsStore.get().visible }))
    },
    'toggle-capture': () => sendAction('toggle-capture'),
    cancel: () => sendAction('cancel'),
    regenerate: () => sendAction('regenerate'),
    'cycle-style': () => sendAction('cycle-style'),
    shorter: () => sendAction('shorter'),
    detailed: () => sendAction('detailed'),
    screenshot: () => {
      const mode = settingsStore?.get().screenshotMode ?? 'region'
      startScreenshotCapture(mode)
    },
  })
  disposeShortcuts = registration.dispose
  pendingShortcutFailures = registration.failed.map((item) => ({ action: item.action, accelerator: item.accelerator }))
  if (pendingShortcutFailures.length > 0) {
    console.warn('[overlay] shortcut conflicts', JSON.stringify(pendingShortcutFailures))
    broadcast('copilot:overlay-command', {
      kind: 'shortcut-failed',
      failed: pendingShortcutFailures,
    } satisfies OverlayCommand)
  }
}

function registerIpc(): void {
  ipcMain.handle('copilot:snapshot', () => snapshot())
  ipcMain.handle('copilot:audio', () => readAudioStatus())
  ipcMain.handle('copilot:resumes', () => listResumes())
  ipcMain.handle('copilot:resume-upload', (_event, fileName: string, data: ArrayBuffer) => uploadResume(fileName, data))
  ipcMain.handle('copilot:resume-activate', (_event, id: string) => activateResume(id))
  ipcMain.handle('copilot:resume-delete', (_event, id: string) => deleteResume(id))
  ipcMain.handle('copilot:resume-project-update', (_event, id: string, patch: ResumeProjectPatch) => updateResumeProject(id, patch))
  ipcMain.handle('copilot:capture-start', (_event, options: CaptureOptions) => connection.startCapture(options))
  ipcMain.handle('copilot:capture-stop', () => connection.stopCapture())
  ipcMain.handle('copilot:audio-sources', (_event, refresh?: boolean) => getAudioSources(Boolean(refresh)))
  ipcMain.handle('copilot:audio-scan', () => scanAudioSources())
  ipcMain.handle('copilot:audio-select', (_event, payload: AudioSelectRequest) =>
    selectAudioSource(payload ?? {}),
  )
  ipcMain.handle('copilot:audio-status', () => getAudioCaptureStatus())
  ipcMain.handle('copilot:audio-switch', (_event, payload: AudioSwitchRequest) =>
    switchAudioCapture(payload ?? {}),
  )
  ipcMain.handle('copilot:answer-cancel', (_event, requestId: string) => cancelAnswer(requestId))
  ipcMain.handle('copilot:answer-regenerate', (_event, requestId: string, style?: string) =>
    regenerateAnswer(requestId, style),
  )
  ipcMain.handle('copilot:answer-latency', (_event, report: AnswerLatencyReport) =>
    reportAnswerLatency(report),
  )
  ipcMain.handle('copilot:screenshot-capture', (_event, mode: unknown) =>
    startScreenshotCapture(isScreenshotMode(mode) ? mode : (settingsStore?.get().screenshotMode ?? 'region')),
  )
  ipcMain.handle('copilot:screenshot-cancel', (_event, requestId?: string) => cancelScreenshot(requestId))
  ipcMain.handle('copilot:screenshot-followup', (_event, requestId: string, question: string, style?: string) =>
    screenshotFollowUp(requestId, question, style),
  )
  ipcMain.handle('copilot:screenshot-regenerate', (_event, requestId: string, style?: string) =>
    screenshotRegenerate(requestId, style),
  )
  ipcMain.handle('copilot:screenshot-reanalyze', (_event, requestId: string, style?: string) =>
    reanalyzeScreenshot(requestId, style),
  )
  ipcMain.handle('copilot:screenshot-forget', (_event, requestId: string) => ({
    forgotten: typeof requestId === 'string' && capturedScreenshots.delete(requestId),
  }))
  ipcMain.handle('copilot:screenshot-save', (_event, requestId: string) =>
    saveScreenshot(typeof requestId === 'string' ? requestId : ''),
  )
  ipcMain.handle('copilot:screenshot-history-clear', () => clearScreenshotHistory())
  ipcMain.handle('copilot:screenshot-latency', (_event, report: ScreenshotLatencyReport) =>
    reportScreenshotLatency(report),
  )
  ipcMain.handle('copilot:screenshot-region-submit', (_event, region: ScreenshotRegion) => {
    if (!pendingRegion || !region || typeof region !== 'object') return
    const valid =
      region.displayId === pendingRegion.displayId &&
      [region.x, region.y, region.width, region.height].every(
        (value) => typeof value === 'number' && Number.isFinite(value),
      ) &&
      region.width > 0 &&
      region.height > 0
    if (!valid) return
    closePendingRegion({
      displayId: region.displayId,
      x: region.x,
      y: region.y,
      width: region.width,
      height: region.height,
    })
  })
  ipcMain.handle('copilot:screenshot-region-cancel', () => {
    closePendingRegion(null)
  })
  ipcMain.handle('copilot:screenshot-clear', () => {
    capturedScreenshots.clear()
    return { cleared: clearScreenshotTempFiles() }
  })
  ipcMain.handle('copilot:overlay-settings', () => settingsStore?.get() ?? null)
  ipcMain.handle('copilot:overlay-settings-update', (_event, patch: Partial<OverlaySettings>) => {
    if (!settingsStore) {
      throw new Error('overlay settings not ready')
    }
    const next = settingsStore.update(patch)
    applyOverlaySettings(next)
    if (patch && typeof patch === 'object' && 'shortcuts' in patch) {
      applyShortcuts(next)
    }
    return next
  })
  ipcMain.handle('copilot:reconnect', async () => {
    runtime = readRuntimeFile()
    connection.setRuntime(runtime)
    await connection.connect()
    return snapshot()
  })
}

async function maybeFinishSmoke(): Promise<void> {
  if (!isSmokeRun || smokeFinished || !rendererLoaded || !mainWindow) {
    return
  }
  const status: CoreStatus = connection.getStatus()
  if (status.phase !== 'connected') {
    return
  }

  smokeFinished = true
  let rendered = false
  try {
    const text = (await mainWindow.webContents.executeJavaScript('document.body.textContent', true)) as string
    rendered = text.includes('Core 服务') && text.includes('已连接')
  } catch {
    rendered = false
  }

  console.log(JSON.stringify({ smoke: rendered ? 'connected' : 'ui-missing', rendered, status }))
  app.exit(rendered ? 0 : 1)
}

function startSmokeWatchdog(): void {
  if (!isSmokeRun) {
    return
  }
  setTimeout(() => {
    if (smokeFinished) {
      return
    }
    smokeFinished = true
    console.log(JSON.stringify({ smoke: 'timeout', status: connection.getStatus() }))
    app.exit(1)
  }, SMOKE_TIMEOUT_MS)
}

void app.whenReady().then(async () => {
  registerRendererProtocol()
  cleanupExpiredScreenshots()
  screenshotCleanupTimer = setInterval(() => {
    cleanupExpiredScreenshots()
  }, SCREENSHOT_TEMP_CLEANUP_INTERVAL_MS)
  screenshotCleanupTimer.unref()
  runtime = readRuntimeFile()
  connection.setRuntime(runtime)
  settingsStore = new OverlaySettingsStore(join(app.getPath('userData'), 'overlay-settings.json'))
  boundsStore = createBoundsStore(join(app.getPath('userData'), 'overlay-window.json'))
  registerIpc()

  mainWindow = createWindow()
  overlayWindow = createOverlayWindow()
  if (isSmokeRun) {
    mainWindow.webContents.on('console-message', (...args: unknown[]) => {
      console.error('[renderer]', args.slice(1).join(' '))
    })
  }
  mainWindow.webContents.on('did-finish-load', () => {
    rendererLoaded = true
    void maybeFinishSmoke()
  })
  overlayWindow.webContents.on('did-finish-load', () => {
    applyOverlaySettings(settingsStore!.get())
    if (!disposeShortcuts) {
      // 页面重载后若快捷键已被释放，按当前设置重新注册，保持生命周期一致。
      applyShortcuts(settingsStore!.get())
    }
    if (pendingShortcutFailures.length > 0) {
      overlayWindow?.webContents.send('copilot:overlay-command', {
        kind: 'shortcut-failed',
        failed: pendingShortcutFailures,
      } satisfies OverlayCommand)
    }
  })
  mainWindow.on('closed', () => {
    mainWindow = null
    isQuitting = true
    if (overlayWindow && !overlayWindow.isDestroyed()) {
      overlayWindow.destroy()
    }
    overlayWindow = null
    if (process.platform !== 'darwin') {
      app.quit()
    }
  })

  const initialSettings = settingsStore.get()
  applyOverlaySettings(initialSettings)
  applyShortcuts(initialSettings)

  unsubscribeAnswer = connection.onAnswerEvent((event) => {
    broadcast('copilot:answer-event', event)
  })
  unsubscribeScreenshot = connection.onScreenshotEvent((event) => {
    if (
      typeof event.requestId === 'string' &&
      (event.type === 'screenshot.completed' ||
        event.type === 'screenshot.cancelled' ||
        event.type === 'screenshot.failed')
    ) {
      settleScreenshotRequest(event.requestId)
    }
    emitScreenshotEvent(event)
  })
  connection.onTranscriptEvent((event: TranscriptEvent) => {
    broadcast('copilot:transcript-event', event)
  })
  connection.onChange((status) => {
    broadcast('copilot:core-status', status)
    void maybeFinishSmoke()
  })

  const onDisplayChange = (): void => ensureOverlayVisible()
  screen.on('display-added', onDisplayChange)
  screen.on('display-removed', onDisplayChange)
  screen.on('display-metrics-changed', onDisplayChange)

  startSmokeWatchdog()
  await connection.connect()
})

app.on('before-quit', () => {
  isQuitting = true
  if (screenshotCleanupTimer) {
    clearInterval(screenshotCleanupTimer)
    screenshotCleanupTimer = null
  }
  if (boundsTimer) {
    clearTimeout(boundsTimer)
    boundsTimer = null
  }
  for (const task of activeScreenshots.values()) {
    task.controller.abort()
  }
  activeScreenshots.clear()
  capturedScreenshots.clear()
  for (const requestId of trackedScreenshots) {
    void cancelCoreScreenshot(requestId, 'app_quit')
  }
  trackedScreenshots.clear()
  closePendingRegion(null)
  disposeShortcuts?.()
  disposeShortcuts = null
})

app.on('window-all-closed', () => {
  isQuitting = true
  disposeShortcuts?.()
  disposeShortcuts = null
  unsubscribeAnswer?.()
  unsubscribeAnswer = null
  unsubscribeScreenshot?.()
  unsubscribeScreenshot = null
  connection.disconnect()
  app.quit()
})
