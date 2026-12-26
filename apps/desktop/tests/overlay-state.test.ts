import { describe, expect, it } from 'vitest'
import type { AnswerEvent, TranscriptEvent } from '../src/shared/bridge'
import type { AudioStatus, CoreStatus } from '../src/shared/status'
import { OverlayState } from '../src/renderer/services/overlay-state'

const CONNECTED: CoreStatus = {
  phase: 'connected',
  url: 'ws://127.0.0.1:9999/ws',
  serverVersion: '2.0.0',
  protocol: 1,
  mode: 'standalone',
  error: null,
  updatedAt: 1,
}

const AUDIO_OK: AudioStatus = { connected: true, roles: { audio: 1, ui: 1 }, error: null }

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

function transcript(overrides: Partial<TranscriptEvent> = {}): TranscriptEvent {
  return {
    type: 'asr.partial',
    sessionId: 'sess_1',
    source: 'loopback',
    text: '什么是',
    isFinal: false,
    ...overrides,
  }
}

describe('OverlayState', () => {
  it('derives listening and connection state', () => {
    const state = new OverlayState()
    expect(state.snapshot().listening).toBe(false)
    state.setCore(CONNECTED)
    state.setAudio(AUDIO_OK)
    state.setCapture(true)
    const view = state.snapshot()
    expect(view.coreConnected).toBe(true)
    expect(view.audioConnected).toBe(true)
    expect(view.capturing).toBe(true)
    expect(view.listening).toBe(true)

    state.setCore({ ...CONNECTED, phase: 'error', error: 'boom' })
    expect(state.snapshot().capturing).toBe(false)
    expect(state.snapshot().coreError).toBe('boom')
  })

  it('tracks partial and final transcripts', () => {
    const state = new OverlayState()
    state.applyTranscript(transcript({ text: '什么是' }))
    expect(state.snapshot().partialText).toBe('什么是')
    state.applyTranscript(transcript({ text: '什么是闭包？', type: 'asr.final', isFinal: true }))
    expect(state.snapshot().partialText).toBe('')
    expect(state.snapshot().finals).toEqual(['什么是闭包？'])
  })

  it('applies started/delta/completed events and ignores stale generations', () => {
    const state = new OverlayState()
    expect(state.applyAnswer(answerEvent('answer.started', { question: '什么是闭包？', questionType: 'technical' }))).toBe(true)
    state.applyAnswer(answerEvent('answer.delta', { delta: '闭包是' }, { sequence: 2 }))
    state.applyAnswer(answerEvent('answer.delta', { delta: '函数和词法作用域的组合。' }, { sequence: 3 }))
    state.applyAnswer(
      answerEvent('answer.completed', { answer: '闭包是函数和词法作用域的组合。', finishReason: 'stop', usage: null }, { sequence: 4 }),
    )
    let view = state.snapshot()
    expect(view.current?.question).toBe('什么是闭包？')
    expect(view.current?.questionType).toBe('technical')
    expect(view.current?.answer).toBe('闭包是函数和词法作用域的组合。')
    expect(view.current?.state).toBe('completed')
    expect(view.generating).toBe(false)

    // 旧 generation 的事件不能覆盖当前答案
    const stale = state.applyAnswer(
      answerEvent('answer.started', { question: '旧问题', questionType: 'general' }, { requestId: 'req_old', generation: 0 }),
    )
    expect(stale).toBe(false)
    view = state.snapshot()
    expect(view.current?.question).toBe('什么是闭包？')
  })

  it('marks superseded running answers as cancelled when a new generation starts', () => {
    const state = new OverlayState()
    state.applyAnswer(answerEvent('answer.started', { question: '第一问', questionType: 'project' }))
    state.applyAnswer(answerEvent('answer.delta', { delta: '部分回答' }, { sequence: 2 }))
    state.applyAnswer(
      answerEvent('answer.started', { question: '追问', questionType: 'follow_up' }, { requestId: 'req_2', generation: 2 }),
    )
    const view = state.snapshot()
    expect(view.current?.requestId).toBe('req_2')
    expect(view.current?.question).toBe('追问')
    expect(view.generating).toBe(true)
    expect(view.history).toHaveLength(2)
    const previous = view.history.find((item) => item.requestId === 'req_1')
    expect(previous?.state).toBe('cancelled')
    expect(previous?.finishReason).toBe('superseded')
  })

  it('handles cancelled/failed and history switching', () => {
    const state = new OverlayState()
    state.applyAnswer(answerEvent('answer.started', { question: '第一问', questionType: 'technical' }))
    state.applyAnswer(
      answerEvent('answer.completed', { answer: '答案一', finishReason: 'stop', usage: null }, { sequence: 2 }),
    )
    state.applyAnswer(
      answerEvent('answer.started', { question: '第二问', questionType: 'hr' }, { requestId: 'req_2', generation: 2 }),
    )
    state.applyAnswer(
      answerEvent('answer.failed', { code: 'timeout', message: 'timeout', retryable: true }, { requestId: 'req_2', generation: 2, sequence: 2 }),
    )
    let view = state.snapshot()
    expect(view.current?.state).toBe('failed')
    expect(view.current?.errorCode).toBe('timeout')
    expect(view.notice).toContain('timeout')
    expect(view.history.map((item) => item.requestId)).toEqual(['req_2', 'req_1'])

    expect(state.selectHistory('req_1')).toBe(true)
    expect(state.selectHistory('missing')).toBe(false)
    view = state.snapshot()
    expect(view.current?.requestId).toBe('req_1')
    expect(view.current?.answer).toBe('答案一')

    state.clearCurrent()
    expect(state.snapshot().current).toBeNull()
    expect(state.snapshot().history).toHaveLength(2)
  })

  it('cycles style and exposes content protection state', () => {
    const state = new OverlayState()
    expect(state.snapshot().style).toBe('natural')
    expect(state.cycleStyle()).toBe('concise')
    expect(state.snapshot().style).toBe('concise')
    state.setStyle('star')
    expect(state.snapshot().style).toBe('star')
    state.setContentProtection(false)
    expect(state.snapshot().contentProtection).toBe(false)
  })
})
