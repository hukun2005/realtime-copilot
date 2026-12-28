import type { EventOf } from '@realtime-copilot/protocol'
import type { AudioSelectRequest, AudioSourcesSnapshot, AudioSwitchRequest } from './audio'
import type { AudioStatus, CoreStatus, DesktopSnapshot } from './status'
import type { OverlayCommand, OverlaySettings } from './overlay'
import type {
  ScreenshotBridgeEvent,
  ScreenshotMode,
  ScreenshotRegion,
} from './screenshot'

export interface TranscriptEvent {
  type: 'asr.partial' | 'asr.final'
  sessionId: string | null
  source: string
  text: string
  isFinal: boolean
}

export interface CaptureOptions {
  loopback: boolean
  mic: boolean
}

/** V2.1.1：悬浮窗首段答案显示延迟上报（T6/T7，wall clock ms）。 */
export interface AnswerLatencyReport {
  requestId: string
  receivedAtMs: number
  displayedAtMs: number
}

/** V2.2：截图首段答案实际显示时间上报（T6；用于独立截图性能统计）。 */
export interface ScreenshotLatencyReport {
  requestId: string
  receivedAtMs?: number
  displayedAtMs?: number
}

export type AnswerEvent = EventOf<
  'answer.started' | 'answer.delta' | 'answer.completed' | 'answer.cancelled' | 'answer.failed'
>

export interface ResumeProjectRecord {
  id: string
  resume_id: string
  project_name: string
  description: string
  role: string
  tech_stack: string[]
  start_date: string | null
  end_date: string | null
  achievements: string[]
  github_urls: string[]
  confidence: number
  source_location: string
}

export interface ResumeRecord {
  id: string
  name: string
  file_name: string
  status: string
  projects: ResumeProjectRecord[]
}

export interface ResumeProjectPatch {
  project_name?: string
  description?: string
  role?: string
  tech_stack?: string[]
  github_urls?: string[]
}

/** preload 通过 contextBridge 暴露的唯一接口；没有通用 invoke/send。 */
export interface CopilotBridge {
  /** 读取一次完整快照（Core 状态 + 运行时信息 + 音频状态）。 */
  snapshot(): Promise<DesktopSnapshot>
  /** 单独读取音频连接状态（Core 的 /healthz）。 */
  audio(): Promise<AudioStatus>
  /** 重新读取 runtime.json 并重连。 */
  reconnect(): Promise<DesktopSnapshot>
  /** 订阅 Core 状态变化；返回取消订阅函数。 */
  onCoreStatus(listener: (status: CoreStatus) => void): () => void
  /** 订阅实时答案事件；返回取消函数。 */
  onAnswerEvent(listener: (event: AnswerEvent) => void): () => void
  /** 订阅 ASR partial/final；返回取消函数。 */
  onTranscriptEvent(listener: (event: TranscriptEvent) => void): () => void
  /** 开始采集（来源由用户显式选择）。 */
  startCapture(options: CaptureOptions): Promise<void>
  /** 停止采集。 */
  stopCapture(): Promise<void>
  /** V2.2：读取音频设备/应用会话/腾讯会议发现结果与当前采集状态（refresh=true 强制重新扫描）。 */
  audioSources(refresh?: boolean): Promise<AudioSourcesSnapshot>
  /** V2.2：强制重新扫描 Windows 音频来源。 */
  scanAudioSources(): Promise<AudioSourcesSnapshot>
  /** V2.2：设置采集策略或手动来源；不会自动重启正在进行的采集。 */
  selectAudioSource(payload: AudioSelectRequest): Promise<AudioSourcesSnapshot>
  /** V2.2：读取实时采集状态、音量与帧统计（不触发子进程扫描）。 */
  audioCaptureStatus(): Promise<AudioSourcesSnapshot>
  /** V2.2：显式切换采集来源/模式（先停止旧会话再按当前策略启动）。 */
  switchAudioCapture(payload?: AudioSwitchRequest): Promise<AudioSourcesSnapshot>
  /** 取消一个答案请求；不影响采集。 */
  cancelAnswer(requestId: string): Promise<boolean>
  /** 简历列表；不含 Token。 */
  resumes(): Promise<ResumeRecord[]>
  /** 上传 PDF/DOCX；只传文件名与字节，不传路径。 */
  uploadResume(fileName: string, data: ArrayBuffer): Promise<ResumeRecord>
  /** 设为当前简历。 */
  activateResume(id: string): Promise<void>
  /** 删除简历及其项目。 */
  deleteResume(id: string): Promise<void>
  /** 编辑项目字段。 */
  updateResumeProject(id: string, patch: ResumeProjectPatch): Promise<ResumeProjectRecord>
  /** 读取悬浮窗设置（不透明度/字号/内容保护/快捷键/回答风格）。 */
  overlaySettings(): Promise<OverlaySettings>
  /** 更新悬浮窗设置并立即应用（窗口、快捷键、内容保护）。 */
  updateOverlaySettings(patch: Partial<OverlaySettings>): Promise<OverlaySettings>
  /** 按指定风格重新生成答案；返回新请求 ID。 */
  regenerateAnswer(requestId: string, style?: string): Promise<{ requestId: string }>
  /** 上报首段答案在悬浮窗实际显示的时间（用于 T6/T7 端到端延迟统计）。 */
  reportAnswerLatency(report: AnswerLatencyReport): Promise<void>
  /** V2.2：启动一次截图问答采集（全屏 / 当前显示器 / 框选区域）；由用户主动触发。 */
  captureScreenshot(mode: ScreenshotMode): Promise<{ requestId: string }>
  /** 取消进行中的截图采集任务（传入 requestId 时仅取消对应任务）。 */
  cancelScreenshot(requestId?: string): Promise<boolean>
  /** 基于同一截图任务上下文继续追问；返回新的追问任务 requestId。 */
  screenshotFollowUp(requestId: string, question: string, style?: string): Promise<{ requestId: string }>
  /** 使用同一题目识别结果重新生成回答；返回新的任务 requestId。 */
  screenshotRegenerate(requestId: string, style?: string): Promise<{ requestId: string }>
  /** 基于当前截图原始图片重新执行识别与分析；返回新的任务 requestId。 */
  reanalyzeScreenshot(requestId: string, style?: string): Promise<{ requestId: string }>
  /** 清除主进程为该截图任务保留的内存图片副本（不删除历史列表）。 */
  forgetScreenshot(requestId: string): Promise<{ forgotten: boolean }>
  /** 用户主动保存当前截图到本地文件（弹出系统保存对话框）。 */
  saveScreenshot(requestId: string): Promise<{ saved: boolean; path?: string }>
  /** 清空 Core 截图历史、主进程内存图片副本与本地临时截图文件。 */
  clearScreenshotHistory(): Promise<{ cleared: number; tempRemoved: number }>
  /** 上报截图首段答案在桌面实际显示时间（独立截图 T6 指标）。 */
  reportScreenshotLatency(report: ScreenshotLatencyReport): Promise<{ recorded: boolean }>
  /** 订阅主进程截图采集与 Core 截图事件。 */
  onScreenshotEvent(listener: (event: ScreenshotBridgeEvent) => void): () => void
  /** 框选窗口提交选择结果（仅区域选择窗口调用）。 */
  submitRegion(region: ScreenshotRegion): Promise<void>
  /** 框选窗口取消选择（Esc / 关闭）。 */
  cancelRegion(): Promise<void>
  /** 订阅主进程转发的快捷键/悬浮窗命令。 */
  onOverlayCommand(listener: (command: OverlayCommand) => void): () => void
  /** 订阅设置变化（来自设置面板或快捷键）。 */
  onOverlaySettings(listener: (settings: OverlaySettings) => void): () => void
}
