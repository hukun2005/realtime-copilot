/**
 * V2 阶段五 / V2.1：悬浮窗纯状态机（不依赖 DOM / Electron，便于 vitest 覆盖）。
 *
 * 输入：Core 状态、音频状态、ASR partial/final、Answer 事件、用户操作；
 * 输出：四区布局所需的只读视图（运行状态 / 当前问题 / 当前回答 / 历史问题）。
 *
 * 内存治理（V2.1）：
 * - questions Map 与 order 数组都严格受 HISTORY_LIMIT 约束，淘汰时同步从 Map 删除；
 * - 当前选中的问题不会被误删（若被淘汰则切换到最新问题）；
 * - generations 仅保留仍被历史视图引用的会话，避免长期运行时无限增长；
 * - reset() 用于会话切换/退出时清理全部会话状态。
 */

import type { AnswerEvent, TranscriptEvent } from '../../shared/bridge'
import type { AudioStatus, CoreStatus } from '../../shared/status'
import { nextAnswerStyle, type AnswerStyleKey } from '../../shared/overlay'

export type OverlayAnswerState = 'idle' | 'running' | 'completed' | 'cancelled' | 'failed'

export interface OverlayQuestionView {
  requestId: string
  sessionId: string
  questionId: string
  generation: number
  question: string
  questionType: string
  state: OverlayAnswerState
  answer: string
  finishReason: string | null
  errorCode: string | null
  /** V2.1 流式风险状态：safe | reviewing | unsupported | failed */
  risk: string
  riskReasons: string[]
  /** V2.1.1：基于 ASR Partial 提前生成的草稿回答（Final 确认后清除）。 */
  draft: boolean
  /** V2.1.2：草稿被 Final 否定/替换/取消后撤销；撤销后不得继续作为有效答案显示。 */
  revoked: boolean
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

export interface OverlayStateSizes {
  questions: number
  order: number
  generations: number
}

export const HISTORY_LIMIT = 20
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

  /** 清空会话数据（切换会话/退出时调用）；保留用户偏好（风格/内容保护）。 */
  reset(): void {
    this.questions.clear()
    this.order = []
    this.currentId = null
    this.generations.clear()
    this.partialText = ''
    this.finals = []
    this.notice = null
    this.capturing = false
  }

  /** 供测试与内存验收使用：当前内部集合大小。 */
  sizes(): OverlayStateSizes {
    return {
      questions: this.questions.size,
      order: this.order.length,
      generations: this.generations.size,
    }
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
    const payload = (event.payload ?? {}) as unknown as Record<string, unknown>
    const existing = this.questions.get(event.requestId)
    const payloadDraft = payload.draft === true
    // V2.1.2：针对已有草稿的撤销事件即使来自旧 generation，也只作用于该 requestId，
    // 不得影响当前新问题，因此跳过会话级 generation 拦截。
    const draftRevocation =
      event.type === 'answer.cancelled' &&
      existing !== undefined &&
      (existing.draft || existing.revoked || payloadDraft)
    if (!draftRevocation) {
      const generation = this.generations.get(event.sessionId)
      if (generation !== undefined && event.generation < generation) return false
      if (generation === undefined || event.generation > generation) {
        this.generations.set(event.sessionId, event.generation)
      }
    }
    let view = existing
    if (view && TERMINAL.has(view.state)) {
      // V2.1.2：已完成的草稿仍可被 Final 确认（空 delta + draft=false）或撤销（answer.cancelled）。
      const completedDraftConfirm =
        view.draft && view.state === 'completed' && event.type === 'answer.delta' && payload.draft === false
      const completedDraftRevoke =
        view.draft && view.state === 'completed' && event.type === 'answer.cancelled'
      if (!completedDraftConfirm && !completedDraftRevoke) return false
    }
    if (!view) {
      view = {
        requestId: event.requestId,
        sessionId: event.sessionId,
        questionId: event.questionId,
        generation: event.generation,
        question: '',
        questionType: 'general',
        state: 'idle',
        answer: '',
        finishReason: null,
        errorCode: null,
        risk: 'reviewing',
        riskReasons: [],
        draft: false,
        revoked: false,
      }
      this.questions.set(event.requestId, view)
      this.order = [event.requestId, ...this.order.filter((id) => id !== event.requestId)]
      this.evictOverflow(event.requestId)
      this.pruneGenerations(event.sessionId)
    }
    view.generation = event.generation
    view.questionId = event.questionId
    const risk = readRisk(payload.risk)
    const riskReasons = readReasons(payload.riskReasons)

    switch (event.type) {
      case 'answer.started': {
        // 新一代问题开始：旧一代仍在 running 的任务视为已被抢占；
        // 未确认的已完成草稿也已失去被确认的机会，一并撤销。
        for (const other of this.questions.values()) {
          if (other === view || other.generation >= event.generation) continue
          if (other.state === 'running' || (other.draft && other.state === 'completed')) {
            other.state = 'cancelled'
            other.finishReason = 'superseded'
            if (other.draft) {
              other.draft = false
              other.revoked = true
              other.answer = ''
            }
          }
        }
        view.question = String(payload.question ?? '')
        view.questionType = String(payload.questionType ?? 'general')
        view.state = 'running'
        view.answer = ''
        view.finishReason = null
        view.errorCode = null
        view.revoked = false
        // 尚未完成真实性检查前不能标记 safe；缺省为 reviewing
        view.risk = risk ?? 'reviewing'
        view.riskReasons = riskReasons
        view.draft = payload.draft === true
        this.currentId = event.requestId
        this.notice = null
        return true
      }
      case 'answer.delta': {
        if (view.state === 'idle') view.state = 'running'
        if (typeof payload.draft === 'boolean') view.draft = payload.draft
        view.answer += String(payload.delta ?? '')
        if (risk) view.risk = risk
        if (riskReasons.length > 0) view.riskReasons = riskReasons
        return true
      }
      case 'answer.completed': {
        view.answer = String(payload.answer ?? view.answer)
        view.finishReason = String(payload.finishReason ?? 'stop')
        view.state = 'completed'
        // V2.1.2：未经过 Final 确认的草稿完成后仍保持 draft 标记，等待确认或撤销。
        view.draft = payload.draft === true
        view.revoked = false
        if (risk) view.risk = risk
        view.riskReasons = riskReasons
        return true
      }
      case 'answer.cancelled': {
        const wasDraft = view.draft || view.revoked || payloadDraft
        view.state = 'cancelled'
        view.finishReason = String(payload.reason ?? 'cancelled')
        view.draft = false
        if (wasDraft) {
          // 被撤销的草稿不得继续作为可直接使用的有效答案显示。
          view.revoked = true
          view.answer = ''
        }
        return true
      }
      case 'answer.failed': {
        view.state = 'failed'
        view.errorCode = String(payload.code ?? 'failed')
        view.draft = false
        view.risk = risk ?? 'failed'
        view.riskReasons = riskReasons
        this.notice = `生成失败：${view.errorCode}`
        return true
      }
      default:
        return false
    }
  }

  /** 历史数组截断时，同步从 questions Map 删除被淘汰项（不删当前项）。 */
  private evictOverflow(latestId: string): void {
    if (this.order.length <= HISTORY_LIMIT) return
    const kept = this.order.slice(0, HISTORY_LIMIT)
    const evicted = this.order.slice(HISTORY_LIMIT)
    if (this.currentId && evicted.includes(this.currentId)) {
      // 当前选中的旧问题被淘汰时，切到最新问题，避免 current 指向已删除对象。
      this.currentId = latestId
    }
    for (const stale of evicted) {
      this.questions.delete(stale)
    }
    this.order = kept
  }

  /** generations 只保留仍被历史视图引用的会话（以及当前事件会话）。 */
  private pruneGenerations(activeSessionId: string): void {
    const alive = new Set<string>([activeSessionId])
    for (const view of this.questions.values()) alive.add(view.sessionId)
    for (const sessionId of [...this.generations.keys()]) {
      if (!alive.has(sessionId)) this.generations.delete(sessionId)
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

const RISK_VALUES = new Set(['safe', 'reviewing', 'unsupported', 'failed'])

function readRisk(value: unknown): string | null {
  return typeof value === 'string' && RISK_VALUES.has(value) ? value : null
}

function readReasons(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value
    .filter((item): item is string => typeof item === 'string' && item.length > 0)
    .slice(0, 6)
    .map((item) => item.slice(0, 160))
}
