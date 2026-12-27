"""V2.1.1 / V2.1.2：基于稳定 ASR Partial 的临时草稿回答控制器。

低风险提前响应：

- 只在功能开关启用、来源为面试官（loopback）、文本达到最小长度、
  连续多次 Partial 稳定、具备明确提问特征、规则分类置信度达标时创建临时回答；
- 临时回答必须标记为草稿（``answer.started.draft=true``），Final 到达后确认、替换或撤销；
- 复用 AnswerRuntime 的 generation / cancel 机制，新问题立即抢占旧问题；
- V2.1.2：每个 Segment 维护明确生命周期状态，同一 Segment 默认只启动一次 provisional 请求；
  失败时仅在错误可重试、未超过最大重试次数且重新满足稳定性条件时受控重试；
- 无法稳定识别时宁可不创建，等待 Final 正常流程。
"""

from __future__ import annotations

import asyncio
import difflib
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ..detection import Question, QuestionEngine, QuestionType, detect_question
from .answer_runtime import AnswerRuntime

_QUESTION_HINT = re.compile(
    r"(什么|怎么|如何|为什么|哪些|是否|吗|呢|？|\?|解释|介绍|说说|谈谈|区别|原理|"
    r"你(在|的|负责|做|主导|实现|设计|开发|搭建|怎么|如何|为什么))"
)
_QUESTION_MARK = re.compile(r"(吗|呢|什么|怎么|如何|为什么|哪些|是否|？|\?)")
_STATEMENT_END = re.compile(r"[。.]\s*$")

LIFECYCLE_NOT_STARTED = "not_started"
LIFECYCLE_RUNNING = "running"
LIFECYCLE_COMPLETED = "completed"
LIFECYCLE_CONFIRMED = "confirmed"
LIFECYCLE_REPLACED = "replaced"
LIFECYCLE_CANCELLED = "cancelled"
LIFECYCLE_FAILED = "failed"


@dataclass
class ProvisionalConfig:
    enabled: bool = False
    min_chars: int = 8
    stable_partials: int = 2
    min_confidence: float = 0.6
    reuse_similarity: float = 0.75
    max_segments: int = 16
    # V2.1.2：失败后的受控重试次数上限（0 表示不重试）。
    max_retries: int = 1


@dataclass(frozen=True)
class FinalDecision:
    action: str  # reuse | cancel | regenerate | none
    request_id: str | None = None


@dataclass
class _SegmentState:
    text: str = ""
    stable: int = 0
    request_id: str | None = None
    question: Question | None = None
    lifecycle_state: str = LIFECYCLE_NOT_STARTED
    started_once: bool = False
    attempt_count: int = 0
    last_error: str | None = None
    last_error_retryable: bool = False
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)


def _normalize(text: str) -> str:
    return re.sub(r"[\s，。！？、；：,.!?;:]+", "", (text or "").strip().lower())


def _similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    return difflib.SequenceMatcher(None, left, right).ratio()


class ProvisionalAnswerController:
    """监听 Partial/Final，决定是否创建、复用、替换或撤销临时回答。"""

    def __init__(
        self,
        *,
        runtime: AnswerRuntime,
        engine: QuestionEngine,
        config: ProvisionalConfig | None = None,
        sources: set[str] | None = None,
        session_id: Any = None,
    ) -> None:
        self._runtime = runtime
        self._engine = engine
        self.config = config or ProvisionalConfig()
        self._sources = sources or {"loopback"}
        self._session_id = session_id
        self._states: dict[tuple[str, str], _SegmentState] = {}
        self._order: deque[tuple[str, str]] = deque()
        # 每 Segment 独立锁：只串行化同一 Segment 的 Partial/Final，不阻塞其他问题或 AnswerRuntime。
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        # 已收到 Final 的 Segment 进入有界关闭集合，防止迟到 Partial 重新创建草稿。
        self._closed: set[tuple[str, str]] = set()
        self._closed_order: deque[tuple[str, str]] = deque()
        self.created = 0
        self.reused = 0
        self.cancelled_on_final = 0
        self.replaced = 0
        self.rejected = 0
        self.retries = 0
        self.failed = 0
        self.duplicate_suppressed = 0
        self.retry_blocked = 0
        self.resets = 0

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def _session(self, override: str | None = None) -> str:
        if override:
            return override
        raw = self._session_id() if callable(self._session_id) else self._session_id
        return raw or "sess_standalone"

    def _lock_for(self, key: tuple[str, str]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _mark_closed(self, key: tuple[str, str]) -> None:
        if key in self._closed:
            return
        self._closed.add(key)
        self._closed_order.append(key)
        limit = max(1, self.config.max_segments) * 4
        while len(self._closed_order) > limit:
            stale = self._closed_order.popleft()
            self._closed.discard(stale)
            if stale not in self._states:
                self._locks.pop(stale, None)

    def _ensure_capacity(self) -> bool:
        """状态回收：优先淘汰最早的终态 Segment；绝不淘汰仍在运行的请求。"""
        limit = max(1, self.config.max_segments)
        if len(self._states) < limit:
            return True
        for candidate in list(self._order):
            state = self._states.get(candidate)
            if state is None:
                self._order.remove(candidate)
                continue
            if state.lifecycle_state not in (LIFECYCLE_RUNNING, LIFECYCLE_NOT_STARTED):
                self._states.pop(candidate, None)
                with_suppress_remove(self._order, candidate)
                if candidate not in self._closed:
                    self._locks.pop(candidate, None)
                if len(self._states) < limit:
                    return True
        # 全部都是未完成请求：不允许无限扩张，拒绝创建新的状态。
        return False

    def _note_partial(self, state: _SegmentState, cleaned: str) -> None:
        normalized = _normalize(cleaned)
        similarity = _similarity(normalized, state.text)
        if state.text and similarity >= 0.92:
            state.stable = int(state.stable) + 1
        else:
            state.stable = 1
        state.text = normalized
        state.updated_at = time.monotonic()

    def _can_retry(self, state: _SegmentState) -> bool:
        return (
            state.lifecycle_state == LIFECYCLE_FAILED
            and state.last_error_retryable
            and state.attempt_count <= max(0, int(self.config.max_retries))
        )

    async def on_partial(
        self,
        *,
        segment_id: str,
        source: str,
        text: str,
        session_id: str | None = None,
    ) -> str | None:
        """处理一条 ASR Partial；满足全部条件时创建临时回答并返回 request_id。"""
        if not self.config.enabled or not segment_id:
            return None
        # 临时回答只用于面试官声音（默认 loopback），明确排除用户自己的麦克风。
        if source == "mic":
            return None
        if "all" not in self._sources and source not in self._sources:
            return None
        cleaned = (text or "").strip()
        if len(_normalize(cleaned)) < self.config.min_chars:
            return None
        key = (source, segment_id)
        async with self._lock_for(key):
            if key in self._closed:
                return None
            state = self._states.get(key)
            if state is None:
                if not self._ensure_capacity():
                    return None
                state = _SegmentState()
                self._states[key] = state
                self._order.append(key)
            state.updated_at = time.monotonic()

            # 与 AnswerRuntime 实际状态对账：完成后不得因 request_id 被清空而重复请求模型。
            if state.request_id is not None:
                if self._runtime.is_running(state.request_id):
                    if state.lifecycle_state != LIFECYCLE_RUNNING:
                        state.lifecycle_state = LIFECYCLE_RUNNING
                    self._note_partial(state, cleaned)
                    self.duplicate_suppressed += 1
                    return None
                status = self._runtime.status(state.request_id)
                runtime_state = str(status.get("state") or "") if status is not None else ""
                if runtime_state == "completed":
                    if state.lifecycle_state not in (LIFECYCLE_CONFIRMED, LIFECYCLE_REPLACED):
                        state.lifecycle_state = LIFECYCLE_COMPLETED
                    self.duplicate_suppressed += 1
                    return None
                if runtime_state == "failed":
                    if state.lifecycle_state != LIFECYCLE_FAILED:
                        state.lifecycle_state = LIFECYCLE_FAILED
                        state.last_error = str(status.get("error") or "") or "failed"
                        state.last_error_retryable = bool(status.get("retryable"))
                        self.failed += 1
                elif runtime_state == "cancelled":
                    state.lifecycle_state = LIFECYCLE_CANCELLED
                    self.duplicate_suppressed += 1
                    return None
                elif state.lifecycle_state == LIFECYCLE_RUNNING:
                    # 任务已被运行时回收/丢失：按不可重试失败处理，避免重复请求。
                    state.lifecycle_state = LIFECYCLE_FAILED
                    state.last_error = state.last_error or "task_missing"
                    state.last_error_retryable = False
                    self.failed += 1

            if state.lifecycle_state in (
                LIFECYCLE_RUNNING,
                LIFECYCLE_COMPLETED,
                LIFECYCLE_CONFIRMED,
                LIFECYCLE_REPLACED,
                LIFECYCLE_CANCELLED,
            ):
                self.duplicate_suppressed += 1
                return None
            if state.lifecycle_state == LIFECYCLE_FAILED and not self._can_retry(state):
                self.retry_blocked += 1
                return None

            self._note_partial(state, cleaned)
            if int(state.stable) < max(1, self.config.stable_partials):
                return None
            if not _QUESTION_HINT.search(cleaned):
                self.rejected += 1
                return None
            if _STATEMENT_END.search(cleaned) and not _QUESTION_MARK.search(cleaned):
                # 明显陈述句不提前回答。
                self.rejected += 1
                return None
            detection = detect_question(
                text=cleaned,
                source=source,
                segment_id=segment_id,
                has_context=self._engine.resolver.has_context(source),
            )
            if not detection.is_question or detection.question_type is QuestionType.STATEMENT:
                self.rejected += 1
                return None
            if detection.confidence < self.config.min_confidence:
                self.rejected += 1
                return None
            question = Question(
                text=cleaned,
                normalized_text=detection.normalized_text,
                question_type=detection.question_type,
                confidence=detection.confidence,
                source=source,
                segment_id=segment_id,
                topic=detection.topic.value,
                topic_confidence=detection.topic_confidence,
                language=detection.language,
            )
            is_retry = state.lifecycle_state == LIFECYCLE_FAILED
            # 在 await 之前先占用生命周期，配合每 Segment 锁保证并发 Partial 不会重复创建任务。
            state.lifecycle_state = LIFECYCLE_RUNNING
            state.started_once = True
            state.attempt_count += 1
            state.last_error = None
            state.last_error_retryable = False
            state.updated_at = time.monotonic()
            self.created += 1
            try:
                request_id = await self._runtime.submit_question(
                    question,
                    session_id=self._session(session_id),
                    provisional=True,
                )
            except Exception as error:
                state.lifecycle_state = LIFECYCLE_FAILED
                state.last_error = type(error).__name__
                state.last_error_retryable = False
                state.updated_at = time.monotonic()
                self.failed += 1
                return None
            state.request_id = request_id
            state.question = question
            state.updated_at = time.monotonic()
            if is_retry:
                self.retries += 1
            return request_id

    async def on_final(
        self,
        *,
        segment_id: str,
        source: str,
        text: str,
        question: Question | None,
        session_id: str | None = None,
    ) -> FinalDecision:
        """Final 到达：基本一致复用；实质差异撤销并重新生成；不再是问题则撤销草稿。"""
        key = (source, segment_id)
        async with self._lock_for(key):
            state = self._states.get(key)
            if state is None or key in self._closed:
                self._mark_closed(key)
                return FinalDecision("none")
            self._mark_closed(key)
            state.updated_at = time.monotonic()
            request_id = state.request_id
            if not request_id:
                return FinalDecision("none")
            status = self._runtime.status(request_id)
            runtime_state = str(status.get("state") or "") if status is not None else ""
            is_provisional_task = bool(status.get("provisional")) if status is not None else False
            if runtime_state == "completed":
                if state.lifecycle_state not in (LIFECYCLE_CONFIRMED, LIFECYCLE_REPLACED):
                    state.lifecycle_state = LIFECYCLE_COMPLETED
            elif runtime_state == "failed":
                if state.lifecycle_state != LIFECYCLE_FAILED:
                    state.lifecycle_state = LIFECYCLE_FAILED
                    state.last_error = str(status.get("error") or "") or "failed"
                    state.last_error_retryable = bool(status.get("retryable"))
                    self.failed += 1
            elif runtime_state == "cancelled":
                state.lifecycle_state = LIFECYCLE_CANCELLED

            if question is None:
                # Final 明确否定问题：无论草稿仍在生成还是已经完成，都必须撤销并通知客户端。
                if state.lifecycle_state in (
                    LIFECYCLE_CONFIRMED,
                    LIFECYCLE_REPLACED,
                    LIFECYCLE_CANCELLED,
                    LIFECYCLE_FAILED,
                ):
                    return FinalDecision("none")
                if state.lifecycle_state == LIFECYCLE_COMPLETED:
                    revoked = await self._runtime.revoke_provisional(
                        request_id, reason="review_rejected", outcome="cancelled"
                    )
                    if revoked:
                        state.lifecycle_state = LIFECYCLE_CANCELLED
                        self.cancelled_on_final += 1
                        return FinalDecision("cancel", request_id)
                    return FinalDecision("none")
                if state.lifecycle_state == LIFECYCLE_RUNNING:
                    cancelled = await self._runtime.cancel(request_id, reason="review_rejected")
                    if cancelled:
                        state.lifecycle_state = LIFECYCLE_CANCELLED
                        self.cancelled_on_final += 1
                        return FinalDecision("cancel", request_id)
                    # 与完成事件竞态：cancel 返回 False 时任务可能已完成，仍需撤销已完成草稿。
                    revoked = await self._runtime.revoke_provisional(
                        request_id, reason="review_rejected", outcome="cancelled"
                    )
                    if revoked:
                        state.lifecycle_state = LIFECYCLE_CANCELLED
                        self.cancelled_on_final += 1
                        return FinalDecision("cancel", request_id)
                return FinalDecision("none")

            final_normalized = _normalize(question.text or text)
            if state.lifecycle_state == LIFECYCLE_COMPLETED:
                if _similarity(final_normalized, state.text) >= self.config.reuse_similarity:
                    confirmed = await self._runtime.confirm_provisional(request_id, question)
                    if confirmed:
                        state.lifecycle_state = LIFECYCLE_CONFIRMED
                        state.question = question
                        self.reused += 1
                        return FinalDecision("reuse", request_id)
                    return FinalDecision("none")
                # 已完成草稿与 Final 实质不同：撤销旧草稿，交给正常 Final 流程重新生成。
                revoked = await self._runtime.revoke_provisional(
                    request_id, reason="superseded", outcome="replaced"
                )
                if revoked:
                    state.lifecycle_state = LIFECYCLE_REPLACED
                    self.replaced += 1
                    return FinalDecision("regenerate", request_id)
                return FinalDecision("none")
            if state.lifecycle_state == LIFECYCLE_RUNNING:
                if not is_provisional_task and status is not None:
                    # 已被确认过的任务（重复 Final）不再重复确认或替换。
                    return FinalDecision("none")
                if _similarity(final_normalized, state.text) >= self.config.reuse_similarity:
                    confirmed = await self._runtime.confirm_provisional(request_id, question)
                    if confirmed:
                        state.lifecycle_state = LIFECYCLE_CONFIRMED
                        state.question = question
                        self.reused += 1
                        return FinalDecision("reuse", request_id)
                    return FinalDecision("none")
                cancelled = await self._runtime.cancel(
                    request_id, reason="superseded", draft_outcome="replaced"
                )
                if cancelled:
                    state.lifecycle_state = LIFECYCLE_REPLACED
                    self.replaced += 1
                    return FinalDecision("regenerate", request_id)
                # 与完成事件竞态：已完成草稿同样需要撤销后重新生成。
                revoked = await self._runtime.revoke_provisional(
                    request_id, reason="superseded", outcome="replaced"
                )
                if revoked:
                    state.lifecycle_state = LIFECYCLE_REPLACED
                    self.replaced += 1
                    return FinalDecision("regenerate", request_id)
                return FinalDecision("none")
            return FinalDecision("none")

    async def reset(self) -> int:
        """采集停止/会话结束时取消/撤销仍存活的临时回答并清空全部状态。"""
        cancelled = 0
        for state in list(self._states.values()):
            request_id = state.request_id
            if not request_id:
                continue
            if state.lifecycle_state == LIFECYCLE_RUNNING and self._runtime.is_running(request_id):
                cancelled += int(await self._runtime.cancel(request_id, reason="session_stopped"))
                state.lifecycle_state = LIFECYCLE_CANCELLED
            elif state.lifecycle_state == LIFECYCLE_COMPLETED:
                status = self._runtime.status(request_id)
                if (
                    status is not None
                    and status.get("provisional")
                    and await self._runtime.revoke_provisional(
                        request_id, reason="session_stopped", outcome="cancelled"
                    )
                ):
                    cancelled += 1
                    state.lifecycle_state = LIFECYCLE_CANCELLED
        self._states.clear()
        self._order.clear()
        self._locks.clear()
        self._closed.clear()
        self._closed_order.clear()
        self.resets += 1
        return cancelled

    def metrics(self) -> dict[str, Any]:
        total = self.created
        return {
            "enabled": self.enabled,
            "created": self.created,
            "reused": self.reused,
            "cancelledOnFinal": self.cancelled_on_final,
            "replaced": self.replaced,
            "rejected": self.rejected,
            "failed": self.failed,
            "retries": self.retries,
            "duplicateSuppressed": self.duplicate_suppressed,
            "retryBlocked": self.retry_blocked,
            "resets": self.resets,
            "activeStates": len(self._states),
            "closedSegments": len(self._closed),
            "reuseRate": round(self.reused / total, 3) if total else 0.0,
            "cancelRate": round(self.cancelled_on_final / total, 3) if total else 0.0,
            "replaceRate": round(self.replaced / total, 3) if total else 0.0,
            "failureRate": round(self.failed / total, 3) if total else 0.0,
        }


def with_suppress_remove(items: deque[tuple[str, str]], key: tuple[str, str]) -> None:
    try:
        items.remove(key)
    except ValueError:
        return
