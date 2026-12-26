/**
 * V2.1：状态轮询控制器。
 *
 * - 防重入：上一次请求未结束时不会启动下一次。
 * - 退避：连续失败按 minFailureDelayMs * backoffFactor^(n-1) 递增，封顶 maxIntervalMs；成功后恢复 baseIntervalMs。
 * - 生命周期：stop() 清除定时器，并忽略仍在途的请求完成回调（不再调度下一次）。
 */

export interface StatusPollerOptions {
  baseIntervalMs?: number
  minFailureDelayMs?: number
  maxIntervalMs?: number
  backoffFactor?: number
  onError?: (cause: unknown) => void
}

export class StatusPoller {
  private readonly baseIntervalMs: number
  private readonly minFailureDelayMs: number
  private readonly maxIntervalMs: number
  private readonly backoffFactor: number
  private readonly onError?: (cause: unknown) => void
  private timer: ReturnType<typeof setTimeout> | undefined
  private running = false
  private inFlight = false
  private consecutiveFailures = 0

  constructor(
    private readonly task: () => Promise<void>,
    options: StatusPollerOptions = {},
  ) {
    this.baseIntervalMs = Math.max(1, options.baseIntervalMs ?? 2500)
    this.minFailureDelayMs = Math.max(1, options.minFailureDelayMs ?? 1000)
    this.maxIntervalMs = Math.max(this.minFailureDelayMs, options.maxIntervalMs ?? 30_000)
    this.backoffFactor = Math.max(1, options.backoffFactor ?? 2)
    this.onError = options.onError
  }

  get active(): boolean {
    return this.running
  }

  get pending(): boolean {
    return this.inFlight
  }

  get failures(): number {
    return this.consecutiveFailures
  }

  start(): void {
    if (this.running) return
    this.running = true
    this.schedule(0)
  }

  stop(): void {
    this.running = false
    if (this.timer !== undefined) {
      clearTimeout(this.timer)
      this.timer = undefined
    }
  }

  /** 立即触发一次（例如 Core 恢复连接后主动同步）；请求在途时直接忽略。 */
  async pollNow(): Promise<void> {
    if (this.inFlight) return
    this.inFlight = true
    try {
      await this.task()
      this.consecutiveFailures = 0
      if (this.running) this.schedule(this.baseIntervalMs)
    } catch (cause) {
      this.consecutiveFailures += 1
      this.onError?.(cause)
      if (this.running) this.schedule(this.failureDelay())
    } finally {
      this.inFlight = false
    }
  }

  private failureDelay(): number {
    const raw = this.minFailureDelayMs * this.backoffFactor ** (this.consecutiveFailures - 1)
    return Math.min(this.maxIntervalMs, Math.max(this.minFailureDelayMs, raw))
  }

  private schedule(delay: number): void {
    if (!this.running) return
    if (this.timer !== undefined) clearTimeout(this.timer)
    this.timer = setTimeout(() => {
      this.timer = undefined
      void this.pollNow()
    }, delay)
  }
}
