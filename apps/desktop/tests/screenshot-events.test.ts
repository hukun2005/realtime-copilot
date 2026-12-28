import { describe, expect, it } from 'vitest'
import { makeEvent } from '@realtime-copilot/protocol'
import { ScreenshotEventGate, isScreenshotCoreEvent, type ScreenshotCoreEvent } from '../src/main/screenshot-events'
import { CoreConnection } from '../src/main/core-connection'
import { screenshotErrorMessage } from '../src/shared/screenshot'

const REQ = 'req_screenshot_0001'

function started(requestId = REQ): ScreenshotCoreEvent {
  return makeEvent('screenshot.started', { mode: 'region', imageCount: 1 }, { requestId })
}

function delta(sequence: number, text = 'A', requestId = REQ): ScreenshotCoreEvent {
  return makeEvent('screenshot.delta', { delta: text, sequence }, { requestId })
}

function completed(sequence: number, requestId = REQ): ScreenshotCoreEvent {
  return makeEvent('screenshot.completed', { answer: '答案', finishReason: 'stop', sequence }, { requestId })
}

describe('ScreenshotEventGate (V2.2 PR4)', () => {
  it('accepts started/state/recognition and ordered deltas', () => {
    const gate = new ScreenshotEventGate()
    expect(gate.accept(started())).toBe(true)
    expect(gate.accept(makeEvent('screenshot.state', { state: 'recognizing' }, { requestId: REQ }))).toBe(true)
    expect(gate.accept(delta(1, 'a'))).toBe(true)
    expect(gate.accept(delta(2, 'b'))).toBe(true)
  })

  it('drops duplicate/out-of-order deltas and steps backwards', () => {
    const gate = new ScreenshotEventGate()
    expect(gate.accept(started())).toBe(true)
    expect(gate.accept(delta(1))).toBe(true)
    expect(gate.accept(delta(1))).toBe(false)
    expect(gate.accept(delta(3))).toBe(true)
    expect(gate.accept(delta(2))).toBe(false)
    expect(gate.accept(delta(0))).toBe(false)
  })

  it('drops any event after terminal and stale completion sequences', () => {
    const gate = new ScreenshotEventGate()
    expect(gate.accept(started())).toBe(true)
    expect(gate.accept(delta(2))).toBe(true)
    expect(gate.accept(completed(1))).toBe(false)
    expect(gate.accept(completed(2))).toBe(true)
    expect(gate.accept(completed(2))).toBe(false)
    expect(gate.accept(delta(3))).toBe(false)
    expect(gate.accept(makeEvent('screenshot.cancelled', { reason: 'x' }, { requestId: REQ }))).toBe(false)

    const other = 'req_screenshot_0002'
    expect(gate.accept(started(other))).toBe(true)
    expect(gate.accept(delta(1, 'x', other))).toBe(true)
    expect(gate.accept(makeEvent('screenshot.failed', { code: 'timeout', message: '超时', retryable: true }, { requestId: other }))).toBe(true)
    expect(gate.accept(delta(2, 'x', other))).toBe(false)
  })

  it('rejects events without requestId and bounds tracked requests', () => {
    const gate = new ScreenshotEventGate(2)
    const missing = makeEvent('screenshot.started', { mode: 'region' })
    expect(gate.accept(missing)).toBe(false)
    expect(gate.accept(started('req_bound_000001'))).toBe(true)
    expect(gate.accept(started('req_bound_000002'))).toBe(true)
    expect(gate.accept(started('req_bound_000003'))).toBe(true)
    // 最早请求已被逐出，可以重新开始（有界内存）。
    expect(gate.accept(started('req_bound_000001'))).toBe(true)
    gate.clear()
    expect(gate.accept(started('req_bound_000002'))).toBe(true)
  })

  it('identifies only screenshot.* event types', () => {
    expect(isScreenshotCoreEvent(started())).toBe(true)
    expect(isScreenshotCoreEvent({ type: 'answer.delta' })).toBe(false)
    expect(isScreenshotCoreEvent({ type: 'screenshot.unknown' })).toBe(false)
  })
})

describe('CoreConnection screenshot event forwarding', () => {
  function dispatch(connection: CoreConnection, event: unknown): void {
    const internal = connection as unknown as { handleMessage: (socket: unknown, text: string) => void }
    internal.handleMessage({ send: () => undefined }, JSON.stringify(event))
  }

  it('forwards gated screenshot events without touching answer listeners', () => {
    const connection = new CoreConnection()
    const screenshots: ScreenshotCoreEvent[] = []
    const answers: unknown[] = []
    const offShot = connection.onScreenshotEvent((event) => screenshots.push(event))
    connection.onAnswerEvent((event) => answers.push(event))

    dispatch(connection, started())
    dispatch(connection, delta(1, 'a'))
    dispatch(connection, delta(1, 'dup'))
    dispatch(connection, delta(2, 'b'))
    dispatch(connection, completed(2))
    dispatch(connection, delta(3, 'late'))

    expect(screenshots.map((event) => event.type)).toEqual([
      'screenshot.started',
      'screenshot.delta',
      'screenshot.delta',
      'screenshot.completed',
    ])
    expect(answers).toHaveLength(0)

    offShot()
    dispatch(connection, started('req_screenshot_0009'))
    expect(screenshots).toHaveLength(4)
  })

  it('keeps answer events isolated from screenshot listeners', () => {
    const connection = new CoreConnection()
    const screenshots: ScreenshotCoreEvent[] = []
    const answers: unknown[] = []
    connection.onScreenshotEvent((event) => screenshots.push(event))
    connection.onAnswerEvent((event) => answers.push(event))

    const answerEvent = {
      v: 1,
      type: 'answer.delta',
      eventId: 'evt_answer_delta_0001',
      requestId: 'req_01JAY0000000000000000001',
      sessionId: 'sess_01JAY0000000000000000001',
      questionId: 'q_01JAY0000000000000000001',
      generation: 2,
      sequence: 2,
      ts: 1763700003000,
      payload: { delta: 'Vue3 使用 Proxy 拦截对象访问。' },
    }
    dispatch(connection, answerEvent)
    expect(answers).toHaveLength(1)
    expect(screenshots).toHaveLength(0)
  })
})

describe('screenshotErrorMessage', () => {
  it('maps core screenshot error codes to readable messages', () => {
    expect(screenshotErrorMessage('screenshot_busy')).toContain('上限')
    expect(screenshotErrorMessage('answer_runtime_unavailable')).toContain('DeepSeek')
    expect(screenshotErrorMessage('no_content')).toContain('没有可识别')
    expect(screenshotErrorMessage('vision_timeout')).toContain('超时')
    expect(screenshotErrorMessage('question_required')).toContain('追问')
    expect(screenshotErrorMessage('unknown_code')).toContain('unknown_code')
  })
})
