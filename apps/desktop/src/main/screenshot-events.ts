import type { EventOf } from '@realtime-copilot/protocol'

/** Core → 桌面的截图事件联合（独立于 answer 事件通道与门控）。 */
export type ScreenshotCoreEvent = EventOf<
  | 'screenshot.started'
  | 'screenshot.state'
  | 'screenshot.recognition'
  | 'screenshot.delta'
  | 'screenshot.completed'
  | 'screenshot.cancelled'
  | 'screenshot.failed'
>

const SCREENSHOT_TYPES = new Set([
  'screenshot.started',
  'screenshot.state',
  'screenshot.recognition',
  'screenshot.delta',
  'screenshot.completed',
  'screenshot.cancelled',
  'screenshot.failed',
])

const TERMINAL_TYPES = new Set(['screenshot.completed', 'screenshot.cancelled', 'screenshot.failed'])

export function isScreenshotCoreEvent(event: { type: string }): event is ScreenshotCoreEvent {
  return SCREENSHOT_TYPES.has(event.type)
}

/**
 * 主进程侧截图事件门控：终态后事件丢弃、重复/乱序 delta 丢弃；有界（默认 64 个 request）。
 * 与 AnswerEventGate 完全独立，互不影响。
 */
export class ScreenshotEventGate {
  private readonly lastSequences = new Map<string, number>()
  private readonly terminals = new Set<string>()
  private order: string[] = []
  private readonly maxRequests: number

  constructor(maxRequests = 64) {
    this.maxRequests = Math.max(1, maxRequests)
  }

  accept(event: ScreenshotCoreEvent): boolean {
    const requestId = event.requestId
    if (typeof requestId !== 'string' || requestId.length === 0) return false
    if (this.terminals.has(requestId)) return false
    switch (event.type) {
      case 'screenshot.started':
        this.touch(requestId)
        return true
      case 'screenshot.delta': {
        const sequence = event.payload.sequence
        const last = this.lastSequences.get(requestId) ?? 0
        if (typeof sequence !== 'number' || sequence <= last) return false
        this.lastSequences.set(requestId, sequence)
        this.touch(requestId)
        return true
      }
      case 'screenshot.completed': {
        const sequence = event.payload.sequence
        const last = this.lastSequences.get(requestId) ?? 0
        if (typeof sequence === 'number' && sequence < last) return false
        if (typeof sequence === 'number') this.lastSequences.set(requestId, Math.max(last, sequence))
        this.markTerminal(requestId)
        return true
      }
      case 'screenshot.cancelled':
      case 'screenshot.failed':
        this.markTerminal(requestId)
        return true
      default:
        this.touch(requestId)
        return true
    }
  }

  private markTerminal(requestId: string): void {
    this.terminals.add(requestId)
    this.touch(requestId)
  }

  private touch(requestId: string): void {
    if (!this.order.includes(requestId)) {
      this.order.push(requestId)
    }
    while (this.order.length > this.maxRequests) {
      const oldest = this.order.shift()
      if (oldest === undefined) break
      this.lastSequences.delete(oldest)
      this.terminals.delete(oldest)
    }
  }

  clear(): void {
    this.lastSequences.clear()
    this.terminals.clear()
    this.order = []
  }
}
