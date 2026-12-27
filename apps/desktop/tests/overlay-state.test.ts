import { describe, expect, it } from 'vitest'
import type { AnswerEvent, TranscriptEvent } from '../src/shared/bridge'
import type { AudioStatus, CoreStatus } from '../src/shared/status'
import { HISTORY_LIMIT, OverlayState } from '../src/renderer/services/overlay-state'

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

describe('OverlayState risk state (V2.1)', () => {
  it('never defaults a started answer to safe and tracks risk updates', () => {
    const state = new OverlayState()
    state.applyAnswer(answerEvent('answer.started', { question: '你在项目里负责什么？', questionType: 'project' }))
    expect(state.snapshot().current?.risk).toBe('reviewing')
    expect(state.snapshot().current?.riskReasons).toEqual([])

    state.applyAnswer(
      answerEvent(
        'answer.delta',
        { delta: '我负责后端开发。', risk: 'unsupported', riskReasons: ['no_evidence_personal_claim: 缺少证据'] },
        { sequence: 2 },
      ),
    )
    let view = state.snapshot()
    expect(view.current?.risk).toBe('unsupported')
    expect(view.current?.riskReasons).toEqual(['no_evidence_personal_claim: 缺少证据'])

    state.applyAnswer(
      answerEvent(
        'answer.completed',
        { answer: '我负责后端开发。', finishReason: 'stop', usage: null, risk: 'unsupported', riskReasons: ['no_evidence_personal_claim: 缺少证据'] },
        { sequence: 3 },
      ),
    )
    view = state.snapshot()
    expect(view.current?.risk).toBe('unsupported')
    expect(view.current?.riskReasons).toHaveLength(1)
  })

  it('marks failed answers with failed risk and ignores invalid risk values', () => {
    const state = new OverlayState()
    state.applyAnswer(answerEvent('answer.started', { question: '什么是闭包？', questionType: 'technical', risk: 'weird' }))
    expect(state.snapshot().current?.risk).toBe('reviewing')
    state.applyAnswer(answerEvent('answer.failed', { code: 'timeout', message: 'timeout', retryable: true, risk: 'failed' }))
    expect(state.snapshot().current?.risk).toBe('failed')
  })
})

describe('OverlayState memory governance (V2.1)', () => {
  function pushQuestions(state: OverlayState, count: number, sessionId = 'sess_mem'): void {
    for (let index = 0; index < count; index += 1) {
      const requestId = `${sessionId}_req_${index}`
      state.applyAnswer(
        answerEvent(
          'answer.started',
          { question: `第 ${index} 个问题？`, questionType: 'technical' },
          { requestId, generation: index + 1, sessionId },
        ),
      )
      state.applyAnswer(
        answerEvent(
          'answer.completed',
          { answer: `答案 ${index}`, finishReason: 'stop', usage: null },
          { requestId, generation: index + 1, sessionId, sequence: 2 },
        ),
      )
    }
  }

  it.each([100, 1000, 10000])('bounds history and Map size after %i questions', (count) => {
    const state = new OverlayState()
    pushQuestions(state, count)
    const sizes = state.sizes()
    expect(sizes.order).toBe(HISTORY_LIMIT)
    expect(sizes.questions).toBe(HISTORY_LIMIT)
    expect(sizes.generations).toBe(1)
    const view = state.snapshot()
    expect(view.history).toHaveLength(HISTORY_LIMIT)
    expect(view.current?.requestId).toBe(`sess_mem_req_${count - 1}`)
    expect(view.current?.answer).toBe(`答案 ${count - 1}`)
    // 历史切换正常，被淘汰的旧请求不可选
    expect(state.selectHistory('sess_mem_req_0')).toBe(false)
    expect(state.selectHistory(`sess_mem_req_${count - 2}`)).toBe(true)
    expect(state.snapshot().current?.requestId).toBe(`sess_mem_req_${count - 2}`)
  })

  it('prunes generations for sessions no longer referenced by history', () => {
    const state = new OverlayState()
    pushQuestions(state, 5, 'sess_a')
    pushQuestions(state, 5, 'sess_b')
    // 两个会话都在历史窗口内
    expect(state.sizes().generations).toBe(2)
    // 再推进 HISTORY_LIMIT 条 sess_c，淘汰 sess_a 的全部记录
    pushQuestions(state, HISTORY_LIMIT + 2, 'sess_c')
    expect(state.sizes().questions).toBe(HISTORY_LIMIT)
    expect(state.sizes().generations).toBe(1)
    expect(state.snapshot().history.every((item) => item.sessionId === 'sess_c')).toBe(true)
  })

  it('never deletes the currently selected question when trimming', () => {
    const state = new OverlayState()
    pushQuestions(state, HISTORY_LIMIT, 'sess_a')
    expect(state.selectHistory('sess_a_req_0')).toBe(true)
    // 新请求产生时旧选中项会被淘汰，current 必须切到有效对象而不是悬空引用
    state.applyAnswer(
      answerEvent(
        'answer.delta',
        { delta: '新答案' },
        { requestId: 'req_new', generation: 1, sessionId: 'sess_b', sequence: 1 },
      ),
    )
    const view = state.snapshot()
    expect(view.current?.requestId).toBe('req_new')
    expect(state.sizes().questions).toBe(HISTORY_LIMIT)
    expect(view.history).toHaveLength(HISTORY_LIMIT)
  })

  it('shows draft state from answer.started and clears it without overwriting first segment', () => {
    const state = new OverlayState()
    state.applyAnswer(
      answerEvent('answer.started', {
        question: '请解释 Vue3 的响应式原理',
        questionType: 'technical',
        risk: 'reviewing',
        draft: true,
      }),
    )
    let view = state.snapshot()
    expect(view.current?.draft).toBe(true)
    expect(view.current?.answer).toBe('')
    state.applyAnswer(answerEvent('answer.delta', { delta: '第一段核心结论。', draft: true }, { sequence: 2 }))
    view = state.snapshot()
    expect(view.current?.draft).toBe(true)
    expect(view.current?.answer).toBe('第一段核心结论。')
    // Final 确认：空 delta + draft=false 只清除草稿标记，不清空已显示首段
    state.applyAnswer(answerEvent('answer.delta', { delta: '', draft: false }, { sequence: 3 }))
    view = state.snapshot()
    expect(view.current?.draft).toBe(false)
    expect(view.current?.answer).toBe('第一段核心结论。')
    state.applyAnswer(
      answerEvent(
        'answer.completed',
        { answer: '第一段核心结论。后续补充。', finishReason: 'stop', usage: null, risk: 'safe' },
        { sequence: 4 },
      ),
    )
    view = state.snapshot()
    expect(view.current?.draft).toBe(false)
    expect(view.current?.answer).toBe('第一段核心结论。后续补充。')
  })

  it('prioritizes new question and keeps realtime answer across disconnect/reconnect polling', () => {
    const state = new OverlayState()
    state.applyAnswer(
      answerEvent('answer.started', { question: '旧问题？', questionType: 'technical', risk: 'reviewing' }),
    )
    state.applyAnswer(
      answerEvent(
        'answer.completed',
        { answer: '旧答案', finishReason: 'stop', usage: null, risk: 'safe' },
        { sequence: 2 },
      ),
    )
    // 新问题到达（草稿）立即切换为当前问题
    state.applyAnswer(
      answerEvent(
        'answer.started',
        { question: '新问题？', questionType: 'technical', risk: 'reviewing', draft: true },
        { requestId: 'req_new', generation: 2, sequence: 1 },
      ),
    )
    state.applyAnswer(
      answerEvent(
        'answer.delta',
        { delta: '新答案首段。', draft: true },
        { requestId: 'req_new', generation: 2, sequence: 2 },
      ),
    )
    expect(state.snapshot().current?.requestId).toBe('req_new')
    // Core 断线与恢复轮询不得覆盖实时答案事件
    state.setCore({ ...CONNECTED, phase: 'disconnected', error: 'closed' })
    state.setAudio({ connected: false, roles: {}, error: null })
    let view = state.snapshot()
    expect(view.current?.requestId).toBe('req_new')
    expect(view.current?.answer).toBe('新答案首段。')
    expect(view.current?.draft).toBe(true)
    state.setCore(CONNECTED)
    state.setAudio(AUDIO_OK)
    view = state.snapshot()
    expect(view.current?.answer).toBe('新答案首段。')
    // 重连后继续追加
    state.applyAnswer(
      answerEvent(
        'answer.delta',
        { delta: '后续补充。', draft: false },
        { requestId: 'req_new', generation: 2, sequence: 3 },
      ),
    )
    view = state.snapshot()
    expect(view.current?.answer).toBe('新答案首段。后续补充。')
    expect(view.current?.draft).toBe(false)
  })

  it('reset clears session state but keeps style and content protection', () => {
    const state = new OverlayState()
    pushQuestions(state, 3)
    state.setStyle('star')
    state.setContentProtection(false)
    state.reset()
    expect(state.sizes()).toEqual({ questions: 0, order: 0, generations: 0 })
    expect(state.snapshot().current).toBeNull()
    expect(state.snapshot().history).toEqual([])
    expect(state.snapshot().style).toBe('star')
    expect(state.snapshot().contentProtection).toBe(false)
  })
})

describe('OverlayState draft revocation (V2.1.2)', () => {
  it('keeps a completed provisional draft marked until Final confirms it', () => {
    const state = new OverlayState()
    state.applyAnswer(
      answerEvent('answer.started', { question: '请解释 Vue3 的响应式原理', questionType: 'technical', draft: true }),
    )
    state.applyAnswer(answerEvent('answer.delta', { delta: '草稿首段。', draft: true }, { sequence: 2 }))
    state.applyAnswer(
      answerEvent('answer.completed', { answer: '草稿首段。', finishReason: 'stop', usage: null, draft: true }, { sequence: 3 }),
    )
    let view = state.snapshot()
    expect(view.current?.state).toBe('completed')
    expect(view.current?.draft).toBe(true)
    expect(view.current?.revoked).toBe(false)
    expect(view.current?.answer).toBe('草稿首段。')

    // Final 确认：已完成草稿收到空 delta + draft=false，只清除草稿标记
    expect(state.applyAnswer(answerEvent('answer.delta', { delta: '', draft: false }, { sequence: 4 }))).toBe(true)
    view = state.snapshot()
    expect(view.current?.draft).toBe(false)
    expect(view.current?.state).toBe('completed')
    expect(view.current?.answer).toBe('草稿首段。')
  })

  it('revokes a completed draft when Final rejects the question', () => {
    const state = new OverlayState()
    state.applyAnswer(
      answerEvent('answer.started', { question: '请解释 Vue3 的响应式原理', questionType: 'technical', draft: true }),
    )
    state.applyAnswer(answerEvent('answer.delta', { delta: '已完成草稿。', draft: true }, { sequence: 2 }))
    state.applyAnswer(
      answerEvent('answer.completed', { answer: '已完成草稿。', finishReason: 'stop', usage: null, draft: true }, { sequence: 3 }),
    )
    expect(
      state.applyAnswer(
        answerEvent('answer.cancelled', { reason: 'review_rejected', draft: true }, { sequence: 4 }),
      ),
    ).toBe(true)
    const view = state.snapshot()
    expect(view.current?.state).toBe('cancelled')
    expect(view.current?.finishReason).toBe('review_rejected')
    expect(view.current?.revoked).toBe(true)
    expect(view.current?.draft).toBe(false)
    expect(view.current?.answer).toBe('')
  })

  it('revokes a running draft and clears partial draft text', () => {
    const state = new OverlayState()
    state.applyAnswer(
      answerEvent('answer.started', { question: '请解释 Vue3 的响应式原理', questionType: 'technical', draft: true }),
    )
    state.applyAnswer(answerEvent('answer.delta', { delta: '临时草稿片段。', draft: true }, { sequence: 2 }))
    state.applyAnswer(
      answerEvent('answer.cancelled', { reason: 'superseded', draft: true }, { sequence: 3 }),
    )
    const view = state.snapshot()
    expect(view.current?.revoked).toBe(true)
    expect(view.current?.answer).toBe('')
    expect(view.current?.draft).toBe(false)
  })

  it('stale revocation for an old draft never touches the new question', () => {
    const state = new OverlayState()
    state.applyAnswer(
      answerEvent('answer.started', { question: '旧问题？', questionType: 'technical', draft: true }),
    )
    state.applyAnswer(answerEvent('answer.delta', { delta: '旧草稿。', draft: true }, { sequence: 2 }))
    state.applyAnswer(
      answerEvent('answer.completed', { answer: '旧草稿。', finishReason: 'stop', usage: null, draft: true }, { sequence: 3 }),
    )
    // 新一代问题开始：旧未确认草稿被撤销
    state.applyAnswer(
      answerEvent(
        'answer.started',
        { question: '新问题？', questionType: 'technical' },
        { requestId: 'req_new', generation: 2 },
      ),
    )
    state.applyAnswer(
      answerEvent('answer.delta', { delta: '新答案。' }, { requestId: 'req_new', generation: 2, sequence: 2 }),
    )
    const before = state.snapshot()
    expect(before.current?.requestId).toBe('req_new')
    expect(before.current?.answer).toBe('新答案。')
    expect(before.current?.revoked).toBe(false)
    const old = before.history.find((item) => item.requestId === 'req_1')
    expect(old?.revoked).toBe(true)
    expect(old?.answer).toBe('')

    // 旧 generation 的撤销事件迟到：只影响旧 requestId，不影响新问题
    state.applyAnswer(
      answerEvent('answer.cancelled', { reason: 'review_rejected', draft: true }, { generation: 1, sequence: 4 }),
    )
    const after = state.snapshot()
    expect(after.current?.requestId).toBe('req_new')
    expect(after.current?.answer).toBe('新答案。')
    expect(after.current?.state).toBe('running')
    expect(after.current?.revoked).toBe(false)
  })

  it('keeps normal answer text on cancellation and does not mark it revoked', () => {
    const state = new OverlayState()
    state.applyAnswer(answerEvent('answer.started', { question: '什么是闭包？', questionType: 'technical' }))
    state.applyAnswer(answerEvent('answer.delta', { delta: '闭包是函数和词法作用域。' }, { sequence: 2 }))
    state.applyAnswer(answerEvent('answer.cancelled', { reason: 'user_cancelled' }, { sequence: 3 }))
    const view = state.snapshot()
    expect(view.current?.state).toBe('cancelled')
    expect(view.current?.revoked).toBe(false)
    expect(view.current?.answer).toBe('闭包是函数和词法作用域。')
  })
})
