/** V2.2 Windows 音频来源管理：共享类型、策略与纯展示辅助函数。 */

export type AudioPolicy =
  | 'auto'
  | 'loopback_only'
  | 'prefer_tencent_meeting'
  | 'manual_app'
  | 'manual_device'

export interface AudioFormatInfo {
  sampleRate: number
  channels: number
  bitsPerSample: number
}

export interface AudioDevice {
  deviceId: string
  deviceName: string
  deviceType: string
  direction: string
  state: string
  isDefault: boolean
  isAvailable: boolean
  supportedFormats: AudioFormatInfo[]
  lastSeenAt: number
}

export interface AudioProcessInfo {
  processId: number
  parentProcessId?: number
  processName: string
  executableName?: string | null
  appPath?: string | null
  displayName?: string | null
  productName?: string | null
  companyName?: string | null
  fileVersion?: string | null
  startedAtMs?: number | null
  isRunning: boolean
}

export interface AudioSessionInfo {
  sessionId: string
  sessionInstanceId?: string
  processId: number
  rootProcessId?: number
  processName: string
  appPath?: string | null
  displayName?: string | null
  state: string
  volume: number
  muted: boolean
  peakLevel: number
  isSystemSounds: boolean
  deviceId: string
  deviceName: string
  isTencentMeeting: boolean
  isBrowser: boolean
  attribution: string
}

export interface AudioApplicationInfo {
  sourceId: string
  processId: number
  rootProcessId?: number
  captureProcessId?: number
  processName: string
  appPath?: string | null
  displayName: string
  productName?: string | null
  startedAtMs?: number | null
  isRunning: boolean
  hasAudioSession: boolean
  sessionState: string
  peakLevel: number
  volume: number
  muted: boolean
  isTencentMeeting: boolean
  isBrowser: boolean
  attribution: string
  relatedProcessIds?: number[]
}

export interface AudioCaptureSourceMetadata {
  sourceId: string
  sourceType: string
  captureMode: string
  processId?: number | null
  processName?: string | null
  deviceId?: string | null
  deviceName?: string | null
  timestamp: number
  status: string
}

export interface AudioCaptureFallback {
  used: boolean
  fromMode: string
  toMode: string
  reason: string
  code: string
  targetSourceId?: string | null
  generation?: number | null
  timestamp?: number
}

export interface TencentMeetingInfo {
  state: string
  failureReason?: string | null
  failureCode?: string | null
  appFound: boolean
  sessionFound: boolean
  audioActive: boolean
  captureAvailable: boolean
  capturing: boolean
  dataReceived: boolean
  processLoopbackSupported: boolean
  rootProcessId?: number | null
  captureProcessId?: number | null
  processes: AudioProcessInfo[]
  sessions: AudioSessionInfo[]
  note?: string | null
}

export interface BrowserAudioInfo {
  detected: boolean
  sessions: AudioSessionInfo[]
  note?: string | null
}

export interface ProcessLoopbackSupport {
  supported: boolean
  minimumBuild: number
  windowsBuild: number
  apiPresent: boolean
  mode: string
  reason?: string | null
}

export interface AudioStatsView {
  frames?: number | null
  bytes?: number | null
  gaps?: number | null
  gapEvents?: number | null
  duplicates?: number | null
  invalid?: number | null
  tooLarge?: number | null
  rateLimited?: number | null
  timestampRegressions?: number | null
  dropped?: number | null
  lastFrameAtMs?: number | null
  lastPeakDbfs?: number | null
  peakDbfs?: number | null
  lastRmsDbfs?: number | null
  sessions?: number | null
}

export interface AudioCaptureView {
  state: string
  since?: number | null
  generation?: number | null
  requestId?: string | null
  mode?: string | null
  deviceId?: string | null
  error?: string | null
  errorCode?: string | null
  captureSource?: AudioCaptureSourceMetadata | null
  requestedSource?: AudioCaptureSourceMetadata | null
  fallback?: AudioCaptureFallback | null
  framesReceived: number
  dataReceived: boolean
  lastFrameAtMs?: number | null
  audio: AudioStatsView
}

export interface AudioSelectionView {
  policy: AudioPolicy
  manualSourceId?: string | null
  manualProcessId?: number | null
  manualDeviceId?: string | null
  requiresRestart: boolean
}

export interface AudioPlanView {
  policy: string
  mode: string
  sourceId: string
  sourceType: string
  captureMode: string
  deviceId?: string | null
  processId?: number | null
  processName?: string | null
  attribution: string
  allowFallback: boolean
  preFallback?: AudioCaptureFallback | null
  reason?: string | null
  note?: string | null
}

export interface AudioDiscoveryMeta {
  source: string
  cached: boolean
  stale: boolean
  durationMs: number
  error?: { code: string; message: string } | null
}

export interface AudioSourcesSnapshot {
  supported: boolean
  platform: string
  windowsBuild: number
  scannedAt?: number | null
  durationMs?: number
  processLoopback: ProcessLoopbackSupport
  devices: AudioDevice[]
  applications: AudioApplicationInfo[]
  audioSessions: AudioSessionInfo[]
  tencentMeeting: TencentMeetingInfo
  browser: BrowserAudioInfo
  warnings: string[]
  discovery: AudioDiscoveryMeta
  capture: AudioCaptureView
  audio: AudioStatsView
  selection: AudioSelectionView
  lastPlan?: AudioPlanView | null
  fallbackHistory: AudioCaptureFallback[]
  lastFallback?: AudioCaptureFallback | null
}

export interface AudioSelectRequest {
  policy?: AudioPolicy
  sourceId?: string
  processId?: number
  deviceId?: string
}

export interface AudioSwitchRequest extends AudioSelectRequest {
  allowFallback?: boolean
  mic?: { enabled?: boolean; deviceId?: string }
}

export const AUDIO_POLICY_OPTIONS: { value: AudioPolicy; label: string; hint: string }[] = [
  { value: 'auto', label: '自动选择', hint: '检测到腾讯会议音频时优先独立采集，否则使用系统回环' },
  { value: 'loopback_only', label: '仅系统回环', hint: '始终采集默认播放设备的整体输出' },
  { value: 'prefer_tencent_meeting', label: '优先腾讯会议独立音频', hint: '不可用时回退到系统回环' },
  { value: 'manual_app', label: '手动指定应用', hint: '进程级采集指定应用及其子进程' },
  { value: 'manual_device', label: '手动指定播放设备', hint: '系统回环采集指定播放设备' },
]

const TENCENT_STATE_LABELS: Record<string, string> = {
  UNKNOWN: '未知（尚未发现或发现不可用）',
  NOT_FOUND: '未发现腾讯会议',
  APP_FOUND: '已发现腾讯会议进程',
  SESSION_FOUND: '已发现相关音频会话',
  AUDIO_ACTIVE: '音频会话正在产生声音',
  CAPTURE_AVAILABLE: '具备独立采集条件',
  CAPTURING: '已启动腾讯会议采集',
  DATA_RECEIVED: '已收到腾讯会议音频数据',
  FAILED: '腾讯会议独立采集失败',
}

/** 腾讯会议状态中文标签；未知状态回退为原始码，避免伪造成功。 */
export function tencentStateLabel(state: string | null | undefined): string {
  if (!state) return '未知'
  return TENCENT_STATE_LABELS[state] ?? state
}

export function tencentStateTone(state: string | null | undefined): 'ok' | 'warn' | 'bad' | 'muted' {
  if (state === 'DATA_RECEIVED' || state === 'CAPTURING' || state === 'CAPTURE_AVAILABLE' || state === 'AUDIO_ACTIVE') {
    return 'ok'
  }
  if (state === 'FAILED') return 'bad'
  if (state === 'APP_FOUND' || state === 'SESSION_FOUND') return 'warn'
  return 'muted'
}

export function captureStateLabel(state: string | null | undefined): string {
  const labels: Record<string, string> = {
    idle: '未采集',
    starting: '启动中',
    capturing: '采集中',
    stopping: '停止中',
    error: '采集失败',
  }
  return state ? (labels[state] ?? state) : '未采集'
}

export function captureStateTone(state: string | null | undefined): 'ok' | 'warn' | 'bad' | 'muted' {
  if (state === 'capturing') return 'ok'
  if (state === 'starting' || state === 'stopping') return 'warn'
  if (state === 'error') return 'bad'
  return 'muted'
}

export function captureModeLabel(mode: string | null | undefined): string {
  const labels: Record<string, string> = {
    loopback: '系统回环',
    system_loopback: '系统回环',
    process: '进程级采集',
    process_loopback: '进程级采集',
    browser_level: '浏览器级音频',
    mic: '麦克风',
    microphone: '麦克风',
  }
  return mode ? (labels[mode] ?? mode) : '—'
}

/** dBFS 电平（-60..0）映射为 0..100 的显示百分比；未知为 0。 */
export function levelPercentFromDbfs(dbfs: number | null | undefined): number {
  if (typeof dbfs !== 'number' || !Number.isFinite(dbfs)) return 0
  const clamped = Math.max(-60, Math.min(0, dbfs))
  return Math.round(((clamped + 60) / 60) * 100)
}

export function formatDbfs(dbfs: number | null | undefined): string {
  if (typeof dbfs !== 'number' || !Number.isFinite(dbfs)) return '—'
  return `${dbfs.toFixed(1)} dB`
}

export function formatClock(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0) return '尚未收到'
  const date = new Date(ms)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

export interface PrivacySummary {
  scope: string
  asr: string
  stop: string
  active: boolean
}

/** 根据真实采集状态生成隐私说明（不把未采集说成正在采集，也不隐藏系统级范围）。 */
export function describePrivacy(snapshot: AudioSourcesSnapshot | null | undefined): PrivacySummary {
  const asr = '音频帧会发送到本机 Core；如已配置 ASR 服务，将转发到该服务进行转写，不会写入日志或上传到无关服务。'
  const stop = '点击“停止采集”可随时停止；应用不会在后台隐藏采集。'
  const capture = snapshot?.capture
  if (!capture || !['starting', 'capturing', 'stopping'].includes(capture.state)) {
    return { scope: '当前未采集音频。', asr, stop, active: false }
  }
  const actual = capture.captureSource ?? null
  const requested = capture.requestedSource ?? null
  const mode = capture.mode ?? actual?.captureMode ?? null
  const processId = actual?.processId ?? requested?.processId ?? null
  const processName = actual?.processName ?? requested?.processName ?? null
  const isTencent = actual?.sourceId?.startsWith('tencent:') || requested?.sourceId?.startsWith('tencent:')
  const isBrowser = actual?.sourceType === 'browser_level' || requested?.sourceType === 'browser_level'

  let scope: string
  if (mode === 'process' && isBrowser) {
    scope = '当前采集的是所选浏览器整个进程树的音频（浏览器级），无法隔离单个标签页。'
  } else if (mode === 'process' && isTencent) {
    scope = '当前仅采集腾讯会议进程及其子进程的音频（进程级），不采集其他应用声音。'
  } else if (mode === 'process') {
    scope = `当前仅采集进程 ${processName || (processId ? `#${processId}` : '未知')} 及其子进程的音频（进程级）。`
  } else {
    const deviceName = actual?.deviceName || (actual?.deviceId ? actual.deviceId : null)
    scope = deviceName
      ? `当前采集播放设备「${deviceName}」的整个系统输出（所有应用播放的声音）。`
      : '当前采集 Windows 默认播放设备的整个系统输出（所有应用播放的声音）。'
  }
  return { scope, asr, stop, active: true }
}

export function errorMessageFromUnknown(cause: unknown): string {
  return cause instanceof Error ? cause.message : String(cause)
}
