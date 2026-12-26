import { app, BrowserWindow, globalShortcut, ipcMain, net, protocol, screen } from 'electron'
import { join, normalize, sep } from 'node:path'
import { pathToFileURL } from 'node:url'
import type { AnswerStatus, AudioStatus, CoreStatus, DesktopSnapshot, RuntimeSummary } from '../shared/status'
import type {
  AnswerEvent,
  AnswerLatencyReport,
  CaptureOptions,
  ResumeProjectPatch,
  ResumeProjectRecord,
  ResumeRecord,
  TranscriptEvent,
} from '../shared/bridge'
import type { OverlayAction, OverlayCommand, OverlaySettings } from '../shared/overlay'
import { CoreConnection } from './core-connection'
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

async function updateResumeProject(id: string, patch: ResumeProjectPatch): Promise<ResumeProjectRecord> {
  return coreApi<ResumeProjectRecord>(`/api/resume-projects/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  })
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
  ipcMain.handle('copilot:answer-cancel', (_event, requestId: string) => cancelAnswer(requestId))
  ipcMain.handle('copilot:answer-regenerate', (_event, requestId: string, style?: string) =>
    regenerateAnswer(requestId, style),
  )
  ipcMain.handle('copilot:answer-latency', (_event, report: AnswerLatencyReport) =>
    reportAnswerLatency(report),
  )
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
  if (boundsTimer) {
    clearTimeout(boundsTimer)
    boundsTimer = null
  }
  disposeShortcuts?.()
  disposeShortcuts = null
})

app.on('window-all-closed', () => {
  isQuitting = true
  disposeShortcuts?.()
  disposeShortcuts = null
  unsubscribeAnswer?.()
  unsubscribeAnswer = null
  connection.disconnect()
  app.quit()
})
