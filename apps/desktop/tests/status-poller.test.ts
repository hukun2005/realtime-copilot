import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { StatusPoller } from '../src/renderer/services/status-poller'

describe('StatusPoller', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('请求未结束时不重叠发起下一次', async () => {
    let release: (() => void) | null = null
    const task = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          release = resolve
        }),
    )
    const poller = new StatusPoller(task, { baseIntervalMs: 1000, minFailureDelayMs: 500, maxIntervalMs: 5000 })
    poller.start()
    await vi.advanceTimersByTimeAsync(0)
    expect(task).toHaveBeenCalledTimes(1)
    expect(poller.pending).toBe(true)

    await vi.advanceTimersByTimeAsync(10_000)
    expect(task).toHaveBeenCalledTimes(1)

    release!()
    await vi.advanceTimersByTimeAsync(0)
    expect(poller.pending).toBe(false)
    await vi.advanceTimersByTimeAsync(999)
    expect(task).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(task).toHaveBeenCalledTimes(2)
    release!()
    poller.stop()
  })

  it('连续失败按退避递增并封顶，成功后恢复基础间隔', async () => {
    let shouldFail = true
    const task = vi.fn(async () => {
      if (shouldFail) throw new Error('core down')
    })
    const onError = vi.fn()
    const poller = new StatusPoller(task, {
      baseIntervalMs: 2500,
      minFailureDelayMs: 1000,
      maxIntervalMs: 5000,
      backoffFactor: 2,
      onError,
    })
    poller.start()
    await vi.advanceTimersByTimeAsync(0)
    expect(task).toHaveBeenCalledTimes(1)
    expect(poller.failures).toBe(1)
    expect(onError).toHaveBeenCalledTimes(1)

    // 第 1 次失败等待 1000ms
    await vi.advanceTimersByTimeAsync(999)
    expect(task).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(task).toHaveBeenCalledTimes(2)
    expect(poller.failures).toBe(2)

    // 第 2 次失败等待 2000ms
    await vi.advanceTimersByTimeAsync(1999)
    expect(task).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(1)
    expect(task).toHaveBeenCalledTimes(3)
    expect(poller.failures).toBe(3)

    // 第 3 次失败 4000ms，之后封顶 5000ms
    await vi.advanceTimersByTimeAsync(4000)
    expect(task).toHaveBeenCalledTimes(4)
    await vi.advanceTimersByTimeAsync(4999)
    expect(task).toHaveBeenCalledTimes(4)
    await vi.advanceTimersByTimeAsync(1)
    expect(task).toHaveBeenCalledTimes(5)

    // 恢复成功后回到 baseIntervalMs=2500
    shouldFail = false
    await vi.advanceTimersByTimeAsync(5000)
    expect(task).toHaveBeenCalledTimes(6)
    expect(poller.failures).toBe(0)
    await vi.advanceTimersByTimeAsync(2499)
    expect(task).toHaveBeenCalledTimes(6)
    await vi.advanceTimersByTimeAsync(1)
    expect(task).toHaveBeenCalledTimes(7)
    poller.stop()
  })

  it('stop 清理定时器并忽略在途请求完成后的再次调度', async () => {
    let release: (() => void) | null = null
    const task = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          release = resolve
        }),
    )
    const poller = new StatusPoller(task, { baseIntervalMs: 1000 })
    poller.start()
    await vi.advanceTimersByTimeAsync(0)
    expect(task).toHaveBeenCalledTimes(1)

    poller.stop()
    expect(poller.active).toBe(false)
    release!()
    await vi.advanceTimersByTimeAsync(0)
    expect(poller.pending).toBe(false)
    await vi.advanceTimersByTimeAsync(10_000)
    expect(task).toHaveBeenCalledTimes(1)

    // stop 后等待中的定时器也会被清理
    const fast = vi.fn(async () => undefined)
    const second = new StatusPoller(fast, { baseIntervalMs: 1000 })
    second.start()
    await vi.advanceTimersByTimeAsync(0)
    expect(fast).toHaveBeenCalledTimes(1)
    second.stop()
    await vi.advanceTimersByTimeAsync(5000)
    expect(fast).toHaveBeenCalledTimes(1)
  })

  it('pollNow 在请求在途时直接忽略，结束后可主动同步', async () => {
    let release: (() => void) | null = null
    const task = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          release = resolve
        }),
    )
    const poller = new StatusPoller(task, { baseIntervalMs: 1000 })
    poller.start()
    await vi.advanceTimersByTimeAsync(0)
    await poller.pollNow()
    expect(task).toHaveBeenCalledTimes(1)
    release!()
    await vi.advanceTimersByTimeAsync(0)
    const pending = poller.pollNow()
    expect(task).toHaveBeenCalledTimes(2)
    release!()
    await pending
    poller.stop()
  })
})
