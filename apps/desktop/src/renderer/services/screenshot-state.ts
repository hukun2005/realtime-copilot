/**
 * V2.2：截图问答渲染态（独立于语音 OverlayState，互不覆盖/清除）。
 *
 * 接收主进程截图采集事件与 Core screenshot.* 事件；有界历史（最多 20 条）。
 */

import {
  screenshotErrorMessage,
  isTerminalScreenshotState,
  type ScreenshotBridgeEvent,
  type ScreenshotState,
  type ScreenshotTaskMode,
} from '../../shared/screenshot'

export interface ScreenshotView {
  requestId: string
  mode: ScreenshotTaskMode
  state: ScreenshotState
  previewDataUrl: string | null
  imageCount: number
  capturedAt: number | null
  recognition: Record<string, unknown> | null
  answer: string
  finishReason: string | null
  errorCode: string | null
  errorLabel: string | null
  createdAt: number
  updatedAt: number
}

export interface ScreenshotSnapshot {
  current: ScreenshotView | null
  history: ScreenshotView[]
  activeCount: number
}

export interface ScreenshotEventLike {
  type: string
  requestId: string
  generation?: number
  payload?: unknown
  /** 桌面采集事件字段（与 Core 事件并存于同一联合类型）。 */
  mode?: ScreenshotTaskMode
  state?: ScreenshotState
  capture?: {
    previewDataUrl?: string
    images?: unknown[]
    capturedAt?: number
  }
  reason?: string
  code?: string
  message?: string
  ts?: number
}

const HISTORY_LIMIT = 20

function payloadOf(event: ScreenshotEventLike): Record<string, unknown> {
  return event.payload && typeof event.payload === 'object'
    ? (event.payload as Record<string, unknown>)
    : {}
}

function cloneView(view: ScreenshotView): ScreenshotView {
  return {
    ...view,
    recognition: view.recognition ? { ...view.recognition } : null,
  }
}

export class ScreenshotOverlayState {
  private readonly views = new Map<string, ScreenshotView>()
  private order: string[] = []
  private currentId: string | null = null
  private readonly historyLimit: number

  constructor(historyLimit = HISTORY_LIMIT) {
    this.historyLimit = Math.max(1, historyLimit)
  }

  /** 应用一条桌面采集或 Core 截图事件；返回是否被接受。 */
  apply(event: ScreenshotEventLike, now = Date.now()): boolean {
    if (!event || typeof event.requestId !== 'string' || event.requestId.length === 0) return false
    const requestId = event.requestId
    const existing = this.views.get(requestId)
    const payload = payloadOf(event)

    if (event.type === 'capture.started') {
      // 相同 requestId 不得重复启动/覆盖已有任务。
      if (existing) return false
      this.createView(requestId, event.mode ?? 'region', 'capturing', now)
      return true
    }
    if (event.type === 'screenshot.started') {
      if (existing) return false
      const mode = typeof payload.mode === 'string' ? (payload.mode as ScreenshotTaskMode) : 'region'
      this.createView(requestId, mode, 'preprocessing', now)
      return true
    }
    if (!existing) return false
    if (isTerminalScreenshotState(existing.state)) return false
    existing.updatedAt = now

    switch (event.type) {
      case 'capture.state':
        if (event.state) existing.state = event.state
        return true
      case 'capture.completed': {
        const capture = event.capture
        existing.previewDataUrl = capture?.previewDataUrl ?? existing.previewDataUrl
        existing.imageCount = Array.isArray(capture?.images) ? capture.images.length : existing.imageCount
        existing.capturedAt = typeof capture?.capturedAt === 'number' ? capture.capturedAt : now
        existing.state = 'preprocessing'
        return true
      }
      case 'capture.cancelled':
        existing.state = 'cancelled'
        existing.finishReason = event.reason ?? 'cancelled'
        return true
      case 'capture.failed':
        existing.state = 'failed'
        existing.errorCode = event.code ?? 'capture_failed'
        existing.errorLabel = event.message ?? screenshotErrorMessage(existing.errorCode)
        return true
      case 'screenshot.state': {
        const state = typeof payload.state === 'string' ? (payload.state as ScreenshotState) : null
        if (state) existing.state = state
        if (typeof payload.language === 'string') existing.recognition = { ...(existing.recognition ?? {}), programmingLanguage: payload.language }
        return true
      }
      case 'screenshot.recognition': {
        const recognition = payload.recognition
        if (recognition && typeof recognition === 'object') {
          existing.recognition = { ...(recognition as Record<string, unknown>) }
        }
        existing.state = 'answering'
        return true
      }
      case 'screenshot.delta':
        existing.state = 'answering'
        existing.answer += typeof payload.delta === 'string' ? payload.delta : ''
        return true
      case 'screenshot.completed':
        existing.answer = typeof payload.answer === 'string' ? payload.answer : existing.answer
        existing.finishReason = typeof payload.finishReason === 'string' ? payload.finishReason : 'stop'
        existing.state = 'completed'
        return true
      case 'screenshot.cancelled':
        existing.state = 'cancelled'
        existing.finishReason = typeof payload.reason === 'string' ? payload.reason : 'cancelled'
        return true
      case 'screenshot.failed': {
        const code = typeof payload.code === 'string' ? payload.code : 'failed'
        existing.state = code === 'timeout' ? 'timeout' : 'failed'
        existing.errorCode = code
        existing.errorLabel = typeof payload.message === 'string' ? payload.message : screenshotErrorMessage(code)
        return true
      }
      default:
        return false
    }
  }

  private createView(requestId: string, mode: ScreenshotTaskMode, state: ScreenshotState, now: number): void {
    const view: ScreenshotView = {
      requestId,
      mode,
      state,
      previewDataUrl: null,
      imageCount: 0,
      capturedAt: null,
      recognition: null,
      answer: '',
      finishReason: null,
      errorCode: null,
      errorLabel: null,
      createdAt: now,
      updatedAt: now,
    }
    this.views.set(requestId, view)
    this.order = [requestId, ...this.order.filter((id) => id !== requestId)]
    this.currentId = requestId
    this.evictOverflow(requestId)
  }

  private evictOverflow(protectedId: string): void {
    if (this.order.length <= this.historyLimit) return
    const keep = new Set<string>()
    if (this.currentId) keep.add(this.currentId)
    keep.add(protectedId)
    // 先淘汰最早终态；仍超出时淘汰最早非保护项。
    const candidates = [...this.order].reverse()
    for (const id of candidates) {
      if (this.order.length <= this.historyLimit) break
      if (keep.has(id)) continue
      const view = this.views.get(id)
      if (view && isTerminalScreenshotState(view.state)) {
        this.views.delete(id)
        this.order = this.order.filter((item) => item !== id)
      }
    }
    for (const id of [...this.order].reverse()) {
      if (this.order.length <= this.historyLimit) break
      if (keep.has(id)) continue
      this.views.delete(id)
      this.order = this.order.filter((item) => item !== id)
    }
  }

  /** 选择历史中的某条截图任务作为当前展示（不改变任务状态）。 */
  select(requestId: string): boolean {
    if (!this.views.has(requestId)) return false
    this.currentId = requestId
    return true
  }

  /** 清除当前截图展示（保留其他历史任务）。 */
  clearCurrent(): void {
    if (!this.currentId) return
    const id = this.currentId
    this.views.delete(id)
    this.order = this.order.filter((item) => item !== id)
    this.currentId = null
  }

  clearHistory(): void {
    this.views.clear()
    this.order = []
    this.currentId = null
  }

  reset(): void {
    this.clearHistory()
  }

  activeCount(): number {
    let count = 0
    for (const view of this.views.values()) {
      if (!isTerminalScreenshotState(view.state)) count += 1
    }
    return count
  }

  snapshot(): ScreenshotSnapshot {
    const current = this.currentId ? this.views.get(this.currentId) ?? null : null
    const history = this.order
      .map((id) => this.views.get(id))
      .filter((view): view is ScreenshotView => view !== undefined)
    return {
      current: current ? cloneView(current) : null,
      history: history.map(cloneView),
      activeCount: this.activeCount(),
    }
  }
}

export type { ScreenshotBridgeEvent }
