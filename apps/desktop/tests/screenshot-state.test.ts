import { describe, expect, it } from 'vitest'
import { ScreenshotOverlayState } from '../src/renderer/services/screenshot-state'

describe('ScreenshotOverlayState (V2.2)', () => {
  it('starts capturing, updates states and keeps preview after capture completes', () => {
    const state = new ScreenshotOverlayState()
    expect(state.apply({ type: 'capture.started', requestId: 'req_1', mode: 'region', ts: 1 }, 100)).toBe(true)
    let snapshot = state.snapshot()
    expect(snapshot.current?.state).toBe('capturing')
    expect(snapshot.current?.mode).toBe('region')
    expect(snapshot.activeCount).toBe(1)

    state.apply({ type: 'capture.state', requestId: 'req_1', state: 'capturing', ts: 2 }, 110)
    state.apply(
      {
        type: 'capture.completed',
        requestId: 'req_1',
        mode: 'region',
        capture: {
          previewDataUrl: 'data:image/png;base64,AAAA',
          images: [{ id: 'img_1' }],
          capturedAt: 120,
        },
        ts: 120,
      },
      120,
    )
    snapshot = state.snapshot()
    expect(snapshot.current?.state).toBe('preprocessing')
    expect(snapshot.current?.previewDataUrl).toBe('data:image/png;base64,AAAA')
    expect(snapshot.current?.imageCount).toBe(1)
    expect(snapshot.current?.capturedAt).toBe(120)
  })

  it('rejects duplicate request ids and ignores events after terminal state', () => {
    const state = new ScreenshotOverlayState()
    expect(state.apply({ type: 'capture.started', requestId: 'req_1', mode: 'display', ts: 1 }, 100)).toBe(true)
    expect(state.apply({ type: 'capture.started', requestId: 'req_1', mode: 'display', ts: 2 }, 105)).toBe(false)
    state.apply({ type: 'capture.failed', requestId: 'req_1', code: 'permission_denied', ts: 3 }, 110)
    let view = state.snapshot().current
    expect(view?.state).toBe('failed')
    expect(view?.errorCode).toBe('permission_denied')
    expect(view?.errorLabel).toContain('权限')
    // 终态后的事件一律忽略，不会重新激活
    expect(state.apply({ type: 'capture.state', requestId: 'req_1', state: 'capturing', ts: 4 }, 120)).toBe(false)
    view = state.snapshot().current
    expect(view?.state).toBe('failed')
  })

  it('handles core screenshot events: recognition, streaming delta, completion and failure', () => {
    const state = new ScreenshotOverlayState()
    state.apply({ type: 'capture.started', requestId: 'req_1', mode: 'region', ts: 1 }, 100)
    state.apply({ type: 'screenshot.state', requestId: 'req_1', payload: { state: 'recognizing' } }, 110)
    expect(state.snapshot().current?.state).toBe('recognizing')
    state.apply(
      {
        type: 'screenshot.recognition',
        requestId: 'req_1',
        payload: { recognition: { questionText: '两数之和', programmingLanguage: 'python' } },
      },
      120,
    )
    expect(state.snapshot().current?.recognition?.questionText).toBe('两数之和')
    expect(state.snapshot().current?.state).toBe('answering')
    state.apply({ type: 'screenshot.delta', requestId: 'req_1', payload: { delta: '思路：' } }, 130)
    state.apply({ type: 'screenshot.delta', requestId: 'req_1', payload: { delta: '哈希表。' } }, 140)
    expect(state.snapshot().current?.answer).toBe('思路：哈希表。')
    state.apply(
      { type: 'screenshot.completed', requestId: 'req_1', payload: { answer: '完整答案', finishReason: 'stop' } },
      150,
    )
    const view = state.snapshot().current
    expect(view?.state).toBe('completed')
    expect(view?.answer).toBe('完整答案')
    expect(view?.finishReason).toBe('stop')
  })

  it('maps timeout failure and cancellation correctly', () => {
    const state = new ScreenshotOverlayState()
    state.apply({ type: 'screenshot.started', requestId: 'req_t', payload: { mode: 'fullscreen' } }, 10)
    state.apply({ type: 'screenshot.failed', requestId: 'req_t', payload: { code: 'timeout', message: '识别超时' } }, 20)
    expect(state.snapshot().current?.state).toBe('timeout')
    expect(state.snapshot().current?.errorLabel).toBe('识别超时')

    state.apply({ type: 'capture.started', requestId: 'req_c', mode: 'region', ts: 1 }, 30)
    state.apply({ type: 'capture.cancelled', requestId: 'req_c', reason: 'cancelled', ts: 2 }, 40)
    expect(state.snapshot().current?.state).toBe('cancelled')
  })

  it('continuous captures stay isolated and do not overwrite earlier tasks', () => {
    const state = new ScreenshotOverlayState()
    state.apply({ type: 'capture.started', requestId: 'req_a', mode: 'region', ts: 1 }, 100)
    state.apply({ type: 'screenshot.recognition', requestId: 'req_a', payload: { recognition: { questionText: 'A' } } }, 110)
    state.apply({ type: 'screenshot.delta', requestId: 'req_a', payload: { delta: 'A答案' } }, 120)
    state.apply({ type: 'capture.started', requestId: 'req_b', mode: 'region', ts: 2 }, 130)
    state.apply({ type: 'screenshot.delta', requestId: 'req_b', payload: { delta: 'B答案' } }, 140)
    const snapshot = state.snapshot()
    expect(snapshot.current?.requestId).toBe('req_b')
    expect(snapshot.current?.answer).toBe('B答案')
    const old = snapshot.history.find((item) => item.requestId === 'req_a')
    expect(old?.answer).toBe('A答案')
    expect(old?.state).toBe('answering')
    // 取消旧请求不影响新请求
    state.apply({ type: 'screenshot.cancelled', requestId: 'req_a', payload: { reason: 'user_cancelled' } }, 150)
    expect(state.snapshot().current?.requestId).toBe('req_b')
    expect(state.snapshot().current?.answer).toBe('B答案')
    expect(state.snapshot().history.find((item) => item.requestId === 'req_a')?.state).toBe('cancelled')
  })

  it('bounds history and supports clearCurrent / reset', () => {
    const state = new ScreenshotOverlayState(3)
    for (let index = 0; index < 6; index += 1) {
      const id = `req_${index}`
      state.apply({ type: 'capture.started', requestId: id, mode: 'display', ts: index }, index)
      state.apply({ type: 'screenshot.completed', requestId: id, payload: { answer: `ans_${index}` } }, index + 1)
    }
    expect(state.snapshot().history).toHaveLength(3)
    state.clearCurrent()
    expect(state.snapshot().current).toBeNull()
    expect(state.snapshot().history.length).toBe(2)
    state.reset()
    expect(state.snapshot().history).toHaveLength(0)
  })

  it('ignores unknown request ids and malformed events', () => {
    const state = new ScreenshotOverlayState()
    expect(state.apply({ type: 'screenshot.delta', requestId: 'req_missing', payload: { delta: 'x' } }, 1)).toBe(false)
    expect(state.apply({ type: 'capture.started', requestId: '', mode: 'display', ts: 1 }, 1)).toBe(false)
  })

  it('supports follow-up tasks and selecting history without overwriting tasks', () => {
    const state = new ScreenshotOverlayState()
    state.apply({ type: 'screenshot.started', requestId: 'req_parent', payload: { mode: 'region' } }, 10)
    state.apply({ type: 'screenshot.completed', requestId: 'req_parent', payload: { answer: '主回答' } }, 20)
    state.apply(
      { type: 'screenshot.started', requestId: 'req_child', payload: { mode: 'follow_up', parentRequestId: 'req_parent' } },
      30,
    )
    expect(state.snapshot().current?.mode).toBe('follow_up')
    state.apply({ type: 'screenshot.delta', requestId: 'req_child', payload: { delta: '追问回答' } }, 40)
    expect(state.snapshot().current?.answer).toBe('追问回答')
    expect(state.select('req_parent')).toBe(true)
    expect(state.snapshot().current?.requestId).toBe('req_parent')
    expect(state.snapshot().current?.answer).toBe('主回答')
    expect(state.snapshot().history.map((item) => item.requestId)).toContain('req_child')
    expect(state.select('req_missing')).toBe(false)
    expect(state.snapshot().current?.requestId).toBe('req_parent')
  })
})
