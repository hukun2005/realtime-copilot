/**
 * V2.1.2：悬浮窗 T6/T7 延迟追踪（纯 TS，依赖注入便于单测）。
 *
 * - T6：Electron 收到首个有效、非空的 answer.delta（answer.started 与空 delta 都不算）；
 * - T7：Overlay 同步状态后，经 Vue nextTick + requestAnimationFrame，确认首段答案
 *   已写入可见 DOM（窗口可见、内容匹配、尺寸/样式可见）后的时间；
 * - 同一 request 只记录一次 T6/T7；取消/失败/卸载会取消待执行上报；
 * - 达到容量上限时优先回收已上报记录；全部为待上报时取消最早一条，绝不误报成功显示。
 */

import type { AnswerEvent, AnswerLatencyReport } from '../../shared/bridge'

export interface PendingAnswerDisplay {
  requestId: string
  firstDelta: string
}

export interface AnswerLatencyDeps {
  now(): number
  /**
   * 调度一次显示检查：实现方需等待 Vue 更新（nextTick）与渲染帧（requestAnimationFrame），
   * 在确认 DOM 实际可见后调用 done(true)，不可见/失败调用 done(false)。
   * 返回取消函数，用于取消/失败/卸载时撤销待执行检查。
   */
  scheduleDisplayCheck(
    requestId: string,
    firstDelta: string,
    done: (visible: boolean) => void,
  ): () => void
  report(report: AnswerLatencyReport): void
  maxEntries?: number
}

interface LatencyEntry {
  requestId: string
  receivedAtMs: number | null
  firstDelta: string
  displayScheduled: boolean
  reported: boolean
  cancelled: boolean
  terminal: boolean
  cancelCheck: (() => void) | null
}

const DEFAULT_MAX_ENTRIES = 32

/** 有效、可读的 delta：非空且不只包含空白字符。 */
export function isReadableDelta(delta: string): boolean {
  return typeof delta === 'string' && delta.trim().length > 0
}

export class AnswerLatencyTracker {
  private readonly entries = new Map<string, LatencyEntry>()
  private readonly maxEntries: number

  constructor(private readonly deps: AnswerLatencyDeps) {
    this.maxEntries = Math.max(1, deps.maxEntries ?? DEFAULT_MAX_ENTRIES)
  }

  /**
   * 处理一条答案事件（必须在 state.applyAnswer 之后调用，并传入其接受结果）。
   * 返回非空表示首个有效 delta 已记录 T6，调用方应同步视图并调用 trackDisplay。
   */
  handleEvent(event: AnswerEvent, accepted: boolean, receivedAtMs: number): PendingAnswerDisplay | null {
    const payload = (event.payload ?? {}) as unknown as Record<string, unknown>
    if (event.type === 'answer.delta') {
      if (!accepted) return null
      const delta = typeof payload.delta === 'string' ? payload.delta : ''
      if (!isReadableDelta(delta)) return null
      let entry = this.entries.get(event.requestId)
      if (entry) {
        // 同一 request 只记录一次 T6/T7；已上报/已取消/已调度的不再重复。
        if (
          entry.cancelled ||
          entry.reported ||
          entry.receivedAtMs !== null ||
          entry.displayScheduled
        ) {
          return null
        }
      } else {
        const created = this.createEntry(event.requestId)
        if (!created) return null
        entry = created
      }
      entry.receivedAtMs = receivedAtMs
      entry.firstDelta = delta
      return { requestId: event.requestId, firstDelta: delta }
    }
    if (event.type === 'answer.cancelled' || event.type === 'answer.failed') {
      // 已取消/已失败请求不得产生迟到的显示上报。
      this.drop(event.requestId)
      return null
    }
    if (event.type === 'answer.completed') {
      const entry = this.entries.get(event.requestId)
      if (!entry) return null
      entry.terminal = true
      if (!entry.displayScheduled) {
        this.drop(event.requestId)
      }
      return null
    }
    return null
  }

  /** 在 Overlay 同步视图（sync）之后调用：等待渲染完成并确认可见后上报 T7。 */
  trackDisplay(pending: PendingAnswerDisplay): void {
    const entry = this.entries.get(pending.requestId)
    if (!entry || entry.cancelled || entry.reported || entry.displayScheduled) return
    if (entry.receivedAtMs === null) return
    entry.displayScheduled = true
    const cancel = this.deps.scheduleDisplayCheck(pending.requestId, pending.firstDelta, (visible) => {
      const current = this.entries.get(pending.requestId)
      if (!current || current !== entry || current.cancelled || current.reported) return
      current.displayScheduled = false
      current.cancelCheck = null
      if (!visible) {
        // 悬浮窗隐藏/内容未进入可见 DOM：不报成功显示，保留为未完成展示样本。
        this.drop(pending.requestId)
        return
      }
      const receivedAtMs = current.receivedAtMs ?? this.deps.now()
      const displayedAtMs = Math.max(receivedAtMs, this.deps.now())
      current.reported = true
      this.deps.report({ requestId: pending.requestId, receivedAtMs, displayedAtMs })
      if (current.terminal) {
        this.entries.delete(pending.requestId)
      }
    })
    entry.cancelCheck = cancel
  }

  /** 页面卸载：取消全部待执行检查并清空记录。 */
  dispose(): void {
    for (const entry of this.entries.values()) {
      entry.cancelled = true
      entry.cancelCheck?.()
      entry.cancelCheck = null
    }
    this.entries.clear()
  }

  size(): number {
    return this.entries.size
  }

  hasEntry(requestId: string): boolean {
    return this.entries.has(requestId)
  }

  private createEntry(requestId: string): LatencyEntry | null {
    if (this.entries.size >= this.maxEntries) {
      this.pruneForCapacity()
    }
    if (this.entries.size >= this.maxEntries) return null
    const entry: LatencyEntry = {
      requestId,
      receivedAtMs: null,
      firstDelta: '',
      displayScheduled: false,
      reported: false,
      cancelled: false,
      terminal: false,
      cancelCheck: null,
    }
    this.entries.set(requestId, entry)
    return entry
  }

  /** 容量回收：优先回收已上报记录；否则取消最早一条待上报记录（安全回收，不误报）。 */
  private pruneForCapacity(): void {
    for (const [requestId, entry] of this.entries) {
      if (entry.reported || entry.cancelled) {
        this.entries.delete(requestId)
        return
      }
    }
    const oldest = this.entries.keys().next().value
    if (typeof oldest === 'string') {
      this.drop(oldest)
    }
  }

  private drop(requestId: string): void {
    const entry = this.entries.get(requestId)
    if (!entry) return
    entry.cancelled = true
    entry.cancelCheck?.()
    entry.cancelCheck = null
    this.entries.delete(requestId)
  }
}
