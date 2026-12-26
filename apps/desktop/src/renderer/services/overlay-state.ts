/**
 * V2 阶段五：悬浮窗纯状态机（不依赖 DOM / Electron，便于 vitest 覆盖）。
 *
 * 输入：Core 状态、音频状态、ASR partial/final、Answer 事件、用户操作；
 * 输出：四区布局所需的只读视图（运行状态 / 当前问题 / 当前回答 / 历史问题）。
 */

import type { AnswerEvent, TranscriptEvent } from '../../shared/bridge'
import type { AudioStatus, CoreStatus } from '../../shared/status'
import { nextAnswerStyle, type AnswerStyleKey } from '../../shared/overlay'

export type OverlayAnswerState = 'idle' | 'running' | 'completed' | 'cancelled' | 'failed'

export interface OverlayQuestionView {
  requestId: string
  questionId: string
  generation: number
  question: string
  questionType: string
  state: OverlayAnswerState
  answer: string
  finishReason: string | null
  errorCode: string | null
}

export interface OverlayView {
  coreConnected: boolean
  coreError: string | null
  audioConnected: boolean
  capturing: boolean
  listening: boolean
  generating: boolean
  partialText: string
  finals: string[]
  current: OverlayQuestionView | null
  history: OverlayQuestionView[]
  style: AnswerStyleKey
  notice: string | null
  contentProtection: boolean
}

const HISTORY_LIMIT = 20
const TERMINAL = new Set<OverlayAnswerState>(['completed', 'cancelled', 'failed'])

export class OverlayState {
  private coreConnected = false
  private coreError: string | null = null
  private audioConnected = false
  private capturing = false
  private partialText = ''
  private finals: string[] = []
  private readonly questions = new Map<string, OverlayQuestionView>()
  private order: string[] = []
  private currentId: string | null = null
  private readonly generations = new Map<string, number>()
  private style: AnswerStyleKey = 'natural'
  private notice: string | null = null
  private contentProtection = true

  setCore(status: CoreStatus): void {
    this.coreConnected = status.phase === 'connected'
    this.coreError = status.error
    if (!this.coreConnected) {
      this.capturing = false
    }
  }

  setAudio(audio: AudioStatus): void {
    this.audioConnected = audio.connected && (audio.roles.audio ?? 0) > 0
  }

  setCapture(capturing: boolean): void {
    this.capturing = capturing
    if (!capturing) this.partialText = ''
  }

  setStyle(style: AnswerStyleKey): void {
    this.style = style
  }

  cycleStyle(direction = 1): AnswerStyleKey {
    this.style = nextAnswerStyle(this.style, direction)
    return this.style
  }

  setContentProtection(enabled: boolean): void {
    this.contentProtection = enabled
  }

  setNotice(notice: string | null): void {
    this.notice = notice
  }

  applyTranscript(event: TranscriptEvent): void {
    if (event.isFinal) {
      this.partialText = ''
      this.finals = [...this.finals.slice(-2), event.text]
      return
    }
    this.partialText = event.text
  }

  applyAnswer(event: AnswerEvent): boolean {
    const generation = this.generations.get(event.sessionId)
    if (generation !== undefined && event.generation < generation) return false
    if (generation === undefined || event.generation > generation) {
      this.generations.set(event.sessionId, event.generation)
    }
    let view = this.questions.get(event.requestId)
    if (view && TERMINAL.has(view.state)) return false
    const payload = (event.payload ?? {}) as unknown as Record<string, unknown>
    if (!view) {
      view = {
        requestId: event.requestId,
        questionId: event.questionId,
        generation: event.generation,
        question: '',
        questionType: 'general',
        state: 'idle',
        answer: '',
        finishReason: null,
        errorCode: null,
      }
      this.questions.set(event.requestId, view)
      this.order = [event.requestId, ...this.order.filter((id) => id !== event.requestId)].slice(0, HISTORY_LIMIT)
      for (const stale of this.order.slice(HISTORY_LIMIT)) this.questions.delete(stale)
    }
    view.generation = event.generation
    view.questionId = event.questionId

    switch (event.type) {
      case 'answer.started': {
        // 新一代问题开始：旧一代仍在 running 的任务视为已被抢占。
        for (const other of this.questions.values()) {
          if (other !== view && other.state === 'running' && other.generation < event.generation) {
            other.state = 'cancelled'
            other.finishReason = 'superseded'
          }
        }
        view.question = String(payload.question ?? '')
        view.questionType = String(payload.questionType ?? 'general')
        view.state = 'running'
        view.answer = ''
        view.finishReason = null
        view.errorCode = null
        this.currentId = event.requestId
        this.notice = null
        return true
      }
      case 'answer.delta': {
        if (view.state === 'idle') view.state = 'running'
        view.answer += String(payload.delta ?? '')
        return true
      }
      case 'answer.completed': {
        view.answer = String(payload.answer ?? view.answer)
        view.finishReason = String(payload.finishReason ?? 'stop')
        view.state = 'completed'
        return true
      }
      case 'answer.cancelled': {
        view.state = 'cancelled'
        view.finishReason = String(payload.reason ?? 'cancelled')
        return true
      }
      case 'answer.failed': {
        view.state = 'failed'
        view.errorCode = String(payload.code ?? 'failed')
        this.notice = `生成失败：${view.errorCode}`
        return true
      }
      default:
        return false
    }
  }

  selectHistory(requestId: string): boolean {
    if (!this.questions.has(requestId)) return false
    this.currentId = requestId
    return true
  }

  clearCurrent(): void {
    this.partialText = ''
    this.finals = []
    const running = this.order.find((id) => this.questions.get(id)?.state === 'running')
    this.currentId = running ?? null
  }

  currentRequestId(): string | null {
    return this.currentId
  }

  snapshot(): OverlayView {
    const history = this.order
      .map((id) => this.questions.get(id))
      .filter((item): item is OverlayQuestionView => item !== undefined)
    return {
      coreConnected: this.coreConnected,
      coreError: this.coreError,
      audioConnected: this.audioConnected,
      capturing: this.capturing,
      listening: this.capturing && this.coreConnected,
      generating: history.some((item) => item.state === 'running'),
      partialText: this.partialText,
      finals: [...this.finals],
      current: this.currentId ? (this.questions.get(this.currentId) ?? null) : null,
      history,
      style: this.style,
      notice: this.notice,
      contentProtection: this.contentProtection,
    }
  }
}
