import { describe, expect, it } from 'vitest'
import type { AnswerEvent, AnswerLatencyReport } from '../src/shared/bridge'
import { AnswerLatencyTracker, isReadableDelta } from '../src/renderer/services/answer-latency'
import { OverlayState } from '../src/renderer/services/overlay-state'

interface ScheduledCheck {
  requestId: string
  firstDelta: string
  done: (visible: boolean) => void
  cancelled: boolean
}

function answerEvent(
  type: AnswerEvent['type'],
  payload: Record<string, unknown>,
  overrides: Partial<AnswerEvent> = {},
): AnswerEvent {
  return {
    type,
    sessionId: 'sess_1',
    requestId: 'req_1',
    questionId: 'q_1',
    generation: 1,
    sequence: 1,
    payload,
    ...overrides,
  } as AnswerEvent
}

function harness(maxEntries?: number) {
  let currentTime = 1000
  const reports: AnswerLatencyReport[] = []
  const scheduled: ScheduledCheck[] = []
  const tracker = new AnswerLatencyTracker({
    now: () => currentTime,
    scheduleDisplayCheck: (requestId, firstDelta, done) => {
      const check: ScheduledCheck = { requestId, firstDelta, done, cancelled: false }
      scheduled.push(check)
      return () => {
        check.cancelled = true
      }
    },
    report: (report) => reports.push(report),
    maxEntries,
  })
  return {
    tracker,
    reports,
    scheduled,
    setTime: (value: number) => {
      currentTime = value
    },
    advance: (delta: number) => {
      currentTime += delta
    },
  }
}

describe('AnswerLatencyTracker T6/T7 (V2.1.2)', () => {
  it('never records T6 on answer.started, empty delta or whitespace-only delta', () => {
    const { tracker, reports, scheduled } = harness()
    expect(tracker.handleEvent(answerEvent('answer.started', { question: '什么是闭包？', questionType: 'technical' }), true, 100)).toBeNull()
    expect(tracker.handleEvent(answerEvent('answer.delta', { delta: '' }), true, 110)).toBeNull()
    expect(tracker.handleEvent(answerEvent('answer.delta', { delta: '   \n\t' }), true, 120)).toBeNull()
    expect(isReadableDelta('')).toBe(false)
    expect(isReadableDelta('  ')).toBe(false)
    expect(isReadableDelta('首段')).toBe(true)
    expect(scheduled).toHaveLength(0)
    expect(reports).toHaveLength(0)
    expect(tracker.size()).toBe(0)
  })

  it('records T6 only for the first readable delta and T7 only after visibility check passes', () => {
    const { tracker, reports, scheduled, advance } = harness()
    const pending = tracker.handleEvent(answerEvent('answer.delta', { delta: '第一段核心结论。' }), true, 250)
    expect(pending).toEqual({ requestId: 'req_1', firstDelta: '第一段核心结论。' })
    tracker.trackDisplay(pending!)
    // Vue 更新/渲染帧完成前不得记录 T7
    expect(reports).toHaveLength(0)
    expect(scheduled).toHaveLength(1)
    expect(scheduled[0]?.requestId).toBe('req_1')

    // 同一请求后续 delta 不重复记录 T6，也不重复调度 T7
    expect(tracker.handleEvent(answerEvent('answer.delta', { delta: '后续内容。' }), true, 280)).toBeNull()
    tracker.trackDisplay(pending!)
    expect(scheduled).toHaveLength(1)

    advance(30)
    scheduled[0]?.done(true)
    expect(reports).toEqual([{ requestId: 'req_1', receivedAtMs: 250, displayedAtMs: 1030 }])
    // 重复 done 不得重复上报
    scheduled[0]?.done(true)
    expect(reports).toHaveLength(1)
  })

  it('does not report display success when the overlay is hidden or DOM not visible', () => {
    const { tracker, reports, scheduled } = harness()
    const pending = tracker.handleEvent(answerEvent('answer.delta', { delta: '第一段。' }), true, 300)
    tracker.trackDisplay(pending!)
    scheduled[0]?.done(false)
    expect(reports).toHaveLength(0)
    expect(tracker.hasEntry('req_1')).toBe(false)
  })

  it('cancels pending display report on cancelled/failed and ignores late callbacks', () => {
    for (const type of ['answer.cancelled', 'answer.failed'] as const) {
      const { tracker, reports, scheduled } = harness()
      const pending = tracker.handleEvent(answerEvent('answer.delta', { delta: '第一段。' }), true, 400)
      tracker.trackDisplay(pending!)
      const check = scheduled[0]
      expect(check).toBeDefined()
      tracker.handleEvent(
        answerEvent(type, type === 'answer.cancelled' ? { reason: 'user_cancelled' } : { code: 'timeout', message: 'x', retryable: true }),
        true,
        410,
      )
      expect(check?.cancelled).toBe(true)
      check?.done(true)
      expect(reports).toHaveLength(0)
      expect(tracker.hasEntry('req_1')).toBe(false)
    }
  })

  it('still reports T7 when completed arrives while the render check is pending, then cleans up', () => {
    const { tracker, reports, scheduled } = harness()
    const pending = tracker.handleEvent(answerEvent('answer.delta', { delta: '第一段。' }), true, 500)
    tracker.trackDisplay(pending!)
    tracker.handleEvent(
      answerEvent('answer.completed', { answer: '第一段。补充。', finishReason: 'stop', usage: null }, { sequence: 2 }),
      true,
      510,
    )
    expect(tracker.hasEntry('req_1')).toBe(true)
    scheduled[0]?.done(true)
    expect(reports).toHaveLength(1)
    expect(tracker.hasEntry('req_1')).toBe(false)
    // 完成后迟到的 delta 不应再次记录
    expect(tracker.handleEvent(answerEvent('answer.delta', { delta: '迟到。' }), false, 520)).toBeNull()
    expect(reports).toHaveLength(1)
  })

  it('ignores rejected deltas (stale generation or terminal state)', () => {
    const { tracker, scheduled } = harness()
    expect(tracker.handleEvent(answerEvent('answer.delta', { delta: '旧答案' }, { generation: 0 }), false, 600)).toBeNull()
    expect(tracker.size()).toBe(0)
    expect(scheduled).toHaveLength(0)
  })

  it('never reports displayedAtMs earlier than receivedAtMs', () => {
    const { tracker, reports, scheduled, setTime } = harness()
    const pending = tracker.handleEvent(answerEvent('answer.delta', { delta: '第一段。' }), true, 900)
    tracker.trackDisplay(pending!)
    setTime(100)
    scheduled[0]?.done(true)
    expect(reports[0]?.receivedAtMs).toBe(900)
    expect(reports[0]?.displayedAtMs).toBe(900)
  })

  it('bounds entries and safely recycles oldest pending or reported entries', () => {
    const { tracker, scheduled } = harness(2)
    const p1 = tracker.handleEvent(answerEvent('answer.delta', { delta: '一' }, { requestId: 'req_1' }), true, 10)
    tracker.trackDisplay(p1!)
    const firstCheck = scheduled[0]
    tracker.handleEvent(answerEvent('answer.delta', { delta: '二' }, { requestId: 'req_2' }), true, 20)
    expect(tracker.size()).toBe(2)
    // 第三条触发容量回收：全部是待上报记录时取消最早一条（安全回收，不误报）
    tracker.handleEvent(answerEvent('answer.delta', { delta: '三' }, { requestId: 'req_3' }), true, 30)
    expect(tracker.size()).toBe(2)
    expect(firstCheck?.cancelled).toBe(true)
    expect(tracker.hasEntry('req_1')).toBe(false)
    expect(tracker.hasEntry('req_2')).toBe(true)
    expect(tracker.hasEntry('req_3')).toBe(true)
    firstCheck?.done(true)

    // 已上报记录优先被回收
    const reportedHarness = harness(2)
    const r1 = reportedHarness.tracker.handleEvent(
      answerEvent('answer.delta', { delta: '甲' }, { requestId: 'req_a' }),
      true,
      40,
    )
    reportedHarness.tracker.trackDisplay(r1!)
    reportedHarness.scheduled[0]?.done(true)
    expect(reportedHarness.reports).toHaveLength(1)
    reportedHarness.tracker.handleEvent(
      answerEvent('answer.delta', { delta: '乙' }, { requestId: 'req_b' }),
      true,
      50,
    )
    expect(reportedHarness.tracker.size()).toBe(2)
    reportedHarness.tracker.handleEvent(
      answerEvent('answer.delta', { delta: '丙' }, { requestId: 'req_c' }),
      true,
      60,
    )
    expect(reportedHarness.tracker.size()).toBe(2)
    expect(reportedHarness.tracker.hasEntry('req_a')).toBe(false)
    expect(reportedHarness.tracker.hasEntry('req_b')).toBe(true)
    expect(reportedHarness.tracker.hasEntry('req_c')).toBe(true)
  })

  it('dispose cancels pending checks and clears entries', () => {
    const { tracker, scheduled, reports } = harness()
    const pending = tracker.handleEvent(answerEvent('answer.delta', { delta: '第一段。' }), true, 700)
    tracker.trackDisplay(pending!)
    tracker.dispose()
    expect(scheduled[0]?.cancelled).toBe(true)
    expect(tracker.size()).toBe(0)
    scheduled[0]?.done(true)
    expect(reports).toHaveLength(0)
  })

  it('integrates with OverlayState: started/empty delta ignored, first readable delta records T6', () => {
    const state = new OverlayState()
    const { tracker, scheduled, reports } = harness()
    const started = answerEvent('answer.started', { question: '什么是闭包？', questionType: 'technical', draft: true })
    expect(tracker.handleEvent(started, state.applyAnswer(started), 800)).toBeNull()
    const empty = answerEvent('answer.delta', { delta: '', draft: true }, { sequence: 2 })
    expect(tracker.handleEvent(empty, state.applyAnswer(empty), 810)).toBeNull()
    const first = answerEvent('answer.delta', { delta: '闭包是函数。', draft: true }, { sequence: 3 })
    const accepted = state.applyAnswer(first)
    expect(accepted).toBe(true)
    const pending = tracker.handleEvent(first, accepted, 820)
    expect(pending).toEqual({ requestId: 'req_1', firstDelta: '闭包是函数。' })
    tracker.trackDisplay(pending!)
    expect(scheduled).toHaveLength(1)
    scheduled[0]?.done(true)
    expect(reports[0]).toEqual({ requestId: 'req_1', receivedAtMs: 820, displayedAtMs: 1000 })
  })
})
