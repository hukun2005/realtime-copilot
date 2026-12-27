"""P51-01 / V2：答案运行时，负责任务、generation、取消、上下文继承、质量检查与事件。"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Protocol

from ..detection import AnswerContext, Detection, Question, QuestionState, QuestionTopic, QuestionType
from ..evaluation.latency import percentile
from ..evaluation.latency_trace import EndToEndLatencyTracker
from .events import RuntimeEvent
from .models import AnswerTask, TaskState
from .quality import AnswerQualityChecker, QualityReport, caveat_for
from .review import ReviewService, ReviewStatus
from .truthfulness import (
    RISK_FAILED,
    RISK_REVIEWING,
    assess_answer,
    combine_risk,
    evaluate_gate,
)


class StreamProvider(Protocol):
    def stream(self, *, question: Question, context: AnswerContext) -> AsyncIterator[str]: ...


class EventPublisher(Protocol):
    async def publish(self, event: RuntimeEvent) -> None: ...


class QualityReviewer(Protocol):
    async def review(self, *, question: str, answer: str, report: QualityReport) -> QualityReport: ...


ContextFactory = Callable[[Question, str | None], Awaitable[AnswerContext]]


class AnswerRuntime:
    def __init__(
        self,
        *,
        provider: StreamProvider,
        publish: Callable[[RuntimeEvent], Awaitable[None]],
        context_factory: ContextFactory | None = None,
        reviewer: ReviewService | None = None,
        quality_checker: AnswerQualityChecker | None = None,
        quality_reviewer: QualityReviewer | None = None,
        timeout_seconds: float = 60.0,
        history_limit: int = 8,
        max_history: int = 20,
        cleanup_keep: int = 100,
        max_sessions: int = 32,
        stats_window: int = 200,
        dedupe_window_seconds: float = 8.0,
        review_mode: str = "background",
        review_confidence_threshold: float = 0.55,
        latency: EndToEndLatencyTracker | None = None,
    ) -> None:
        if review_mode not in ("blocking", "background", "off"):
            raise ValueError(f"unknown review_mode: {review_mode}")
        self._provider = provider
        self._publish = publish
        self._context_factory = context_factory or _default_context
        self._reviewer = reviewer
        self._review_mode = review_mode
        self._review_threshold = review_confidence_threshold
        self._latency = latency
        self._review_tasks: dict[str, asyncio.Task[None]] = {}
        self._review_deferred = 0
        self._review_skipped = 0
        self._background_review_rejected = 0
        self._background_review_confirmed = 0
        self._background_review_stale = 0
        self._provisional_submissions = 0
        self._provisional_revoked = 0
        self._quality_checker = quality_checker
        self._quality_reviewer = quality_reviewer
        self._timeout_seconds = timeout_seconds
        self._history_limit = max(1, history_limit)
        self._max_history = max(1, max_history)
        self._cleanup_keep = max(0, cleanup_keep)
        self._max_sessions = max(1, max_sessions)
        self._stats_window = max(1, stats_window)
        self._dedupe_window = max(0.0, dedupe_window_seconds)
        self._recent_submissions: deque[tuple[str, str, float, str]] = deque(maxlen=64)
        self._tasks: dict[str, AnswerTask] = {}
        self._handles: dict[str, asyncio.Task[None]] = {}
        self._session_active: dict[str, str] = {}
        self._generations: dict[str, int] = {}
        self._cancel_reasons: dict[str, str] = {}
        self._question_requests: dict[tuple[str, str], str] = {}
        self._history: dict[str, list[dict[str, object]]] = {}
        self._submitted = 0
        self._completed = 0
        self._cancelled = 0
        self._failed = 0
        self._superseded = 0
        self._stale_delta_suppressed = 0
        # 有界样本窗口：只保留最近 stats_window 条，避免长时间运行内存无界增长。
        self._first_token_ms: deque[float] = deque(maxlen=self._stats_window)
        self._cancel_latency_ms: deque[float] = deque(maxlen=self._stats_window)
        self._session_order: list[str] = []
        self._quality_issues: dict[str, int] = {}
        self.publish_errors = 0

    async def submit_question(
        self,
        question: Question,
        *,
        session_id: str,
        project_id: str | None = None,
        answer_style: str | None = None,
        parent_request_id: str | None = None,
        dedupe: bool = True,
        provisional: bool = False,
    ) -> str:
        if provisional:
            # V2.1.2 幂等保护：同一会话同一 Segment 只允许一个运行中的 provisional 请求。
            for candidate in self._tasks.values():
                if (
                    candidate.provisional
                    and candidate.session_id == session_id
                    and candidate.question.segment_id == question.segment_id
                    and candidate.state is TaskState.RUNNING
                ):
                    return candidate.request_id
        existing = self._question_requests.get((session_id, question.id))
        if (
            dedupe
            and existing is not None
            and existing in self._tasks
            and self._tasks[existing].state not in (
                TaskState.COMPLETED,
                TaskState.CANCELLED,
                TaskState.FAILED,
            )
        ):
            return existing
        now = asyncio.get_running_loop().time()
        normalized = question.normalized_text.strip().lower()
        if dedupe and self._dedupe_window > 0 and normalized:
            # 同一会话内短时间内重复提交相同问题（如 ASR 重复 final）不再重复生成。
            while self._recent_submissions and now - self._recent_submissions[0][2] > self._dedupe_window:
                self._recent_submissions.popleft()
            for recent_session, recent_text, _ts, recent_id in reversed(self._recent_submissions):
                if recent_session != session_id or recent_text != normalized:
                    continue
                recent_task = self._tasks.get(recent_id)
                if recent_task is not None and recent_task.state in (
                    TaskState.RUNNING,
                    TaskState.COMPLETED,
                ):
                    return recent_id

        active = self._session_active.get(session_id)
        if active is not None:
            await self.cancel(active, reason="superseded")

        generation = self._generations.get(session_id, 0) + 1
        self._generations[session_id] = generation
        self._touch_session(session_id)
        request_id = "req_" + uuid.uuid4().hex
        task = AnswerTask(
            request_id=request_id,
            session_id=session_id,
            question=question,
            generation=generation,
            answer_style=answer_style,
            parent_request_id=parent_request_id,
            provisional=provisional,
        )
        if provisional:
            self._provisional_submissions += 1
        self._tasks[request_id] = task
        self._session_active[session_id] = request_id
        self._question_requests[(session_id, question.id)] = request_id
        if normalized:
            self._recent_submissions.append((session_id, normalized, now, request_id))
        self._submitted += 1
        self._append_history(task)
        self.cleanup(keep=self._cleanup_keep)
        task.state = TaskState.RUNNING
        task.started_at = asyncio.get_running_loop().time()
        if self._latency is not None:
            self._latency.mark_runtime_start(
                question_id=question.id,
                request_id=request_id,
                started_at=task.started_at,
                segment_id=question.segment_id,
                provider=type(self._provider).__name__,
            )
        self._handles[request_id] = asyncio.create_task(
            self._execute(task, project_id=project_id)
        )
        return request_id

    async def confirm_provisional(self, request_id: str, question: Question) -> bool:
        """ASR Final 与临时草稿基本一致时复用现有生成任务，不重复发起模型请求。

        同时支持仍在生成（RUNNING）与已完成（COMPLETED）的草稿：
        只更新问题文本/类型并通知前端草稿已确认；已流出的首段答案保持不变。
        """
        task = self._tasks.get(request_id)
        if (
            task is None
            or not task.provisional
            or task.state not in (TaskState.RUNNING, TaskState.COMPLETED)
        ):
            return False
        task.provisional = False
        task.question = question
        self._question_requests[(task.session_id, question.id)] = request_id
        for entry in self._history.get(task.session_id, []):
            if entry.get("requestId") == request_id:
                entry["question"] = question.text
                entry["questionId"] = question.id
                entry["questionType"] = question.question_type.value
        self._sync_history(task)
        if self._latency is not None:
            self._latency.mark_draft_confirmed(request_id)
        await self._emit(
            task,
            "answer.delta",
            {
                "delta": "",
                "risk": task.risk,
                "riskReasons": list(task.risk_reasons),
                "draft": False,
            },
        )
        return True

    async def revoke_provisional(
        self,
        request_id: str,
        *,
        reason: str = "review_rejected",
        outcome: str = "cancelled",
    ) -> bool:
        """撤销临时草稿（包括已经完成的草稿），并发送可识别的失效事件。

        - RUNNING：复用 cancel 机制取消模型请求并发送 answer.cancelled{draft:true}；
        - COMPLETED：将任务标记为已撤销、清空历史中的草稿正文并发送同样的失效事件；
        - 仅 provisional 草稿可撤销，已确认/普通答案返回 False。
        """
        task = self._tasks.get(request_id)
        if task is None or not task.provisional:
            return False
        if task.state is TaskState.RUNNING:
            return await self.cancel(request_id, reason=reason, draft_outcome=outcome)
        if task.state is not TaskState.COMPLETED:
            return False
        task.revoked = True
        task.finish(TaskState.CANCELLED)
        self._provisional_revoked += 1
        self._sync_history(task)
        self._mark_history_revoked(task)
        self._cancel_review_task(request_id)
        if self._latency is not None:
            if outcome == "replaced":
                self._latency.mark_draft_replaced(request_id)
            else:
                self._latency.mark_draft_cancelled(request_id)
        await self._emit(task, "answer.cancelled", {"reason": reason, "draft": True})
        return True

    def is_running(self, request_id: str) -> bool:
        task = self._tasks.get(request_id)
        return task is not None and task.state is TaskState.RUNNING

    def provisional_request_for(self, session_id: str, segment_id: str) -> str | None:
        """按会话与 segment 查找仍在运行的临时回答任务（供 Partial 控制器复用/确认）。"""
        for task in self._tasks.values():
            if (
                task.provisional
                and task.session_id == session_id
                and task.question.segment_id == segment_id
                and task.state is TaskState.RUNNING
            ):
                return task.request_id
        return None

    async def regenerate(self, request_id: str, *, answer_style: str | None = None) -> str | None:
        """用新的回答风格重新生成指定任务的答案；原任务不存在返回 None。"""
        task = self._tasks.get(request_id)
        if task is None:
            return None
        style = answer_style or task.answer_style or "natural"
        return await self.submit_question(
            task.question,
            session_id=task.session_id,
            answer_style=style,
            parent_request_id=task.parent_request_id,
            dedupe=False,
        )

    async def _execute(self, task: AnswerTask, *, project_id: str | None) -> None:
        try:
            started_payload: dict[str, object] = {
                "question": task.question.text,
                "questionType": task.question.question_type.value,
                "status": "running",
                # 尚未完成真实性检查前不能标记 safe
                "risk": RISK_REVIEWING,
            }
            if task.provisional:
                started_payload["draft"] = True
            await self._emit(task, "answer.started", started_payload)
            if task.question.confidence < self._review_threshold:
                # 低置信度问题走谨慎处理：保留风险原因，不阻塞首段输出。
                task.risk_reasons = ("low_confidence_question",)
            if self._reviewer is not None and self._review_mode == "blocking":
                detection = self._detection_of(task)
                outcome = await self._reviewer.review(question=task.question, detection=detection)
                if not self._reviewer.should_answer(outcome, detection):
                    self._advance_question(task.question, QuestionState.IGNORED)
                    task.finish(TaskState.CANCELLED)
                    await self._emit(task, "answer.cancelled", {"reason": "review_rejected"})
                    self._cancelled += 1
                    self._sync_history(task)
                    return
                # 低置信度/分类不一致时采用模型复核结果；原始问题文本保持不变。
                if (
                    outcome.decision in (ReviewStatus.CONFIRMED, ReviewStatus.UNCERTAIN)
                    and outcome.question_type is not QuestionType.STATEMENT
                    and outcome.question_type is not task.question.question_type
                ):
                    task.question.question_type = outcome.question_type
            elif self._reviewer is not None and self._review_mode == "background":
                # V2.1.1：Review 不再阻塞首段回答；仅低置信度/疑似非问题/明显歧义才后台复核。
                if self._needs_review(task):
                    self._review_deferred += 1
                    self._start_background_review(task)
                else:
                    self._review_skipped += 1
            else:
                self._review_skipped += 1
            self._advance_question(
                task.question, QuestionState.CONFIRMED, QuestionState.ANSWERING
            )
            context = self._context_factory(task.question, project_id)
            if inspect.isawaitable(context):
                context = await context
            context = self._enrich_context(task, context)
            gate = evaluate_gate(context)
            last_checked_chars = 0
            async with asyncio.timeout(self._timeout_seconds):
                async for chunk in self._provider.stream(question=task.question, context=context):
                    if not self._is_current(task):
                        self._stale_delta_suppressed += 1
                        return
                    if not chunk:
                        continue
                    if task.first_token_ms is None:
                        task.first_token_ms = round(
                            (asyncio.get_running_loop().time() - (task.started_at or 0.0)) * 1000, 1
                        )
                        self._first_token_ms.append(task.first_token_ms)
                        if self._latency is not None:
                            self._latency.mark_first_token(task.request_id)
                    task.text += chunk
                    # 流式风险检查：轻量确定性扫描（句末标点或每 24 字触发一次，避免每 chunk 全量重扫）
                    should_check = (
                        task.risk != "unsupported"
                        and (
                            any(mark in chunk for mark in "。！？!?；;\n")
                            or len(task.text) - last_checked_chars >= 24
                        )
                    )
                    if should_check:
                        last_checked_chars = len(task.text)
                        streaming = assess_answer(
                            task.text, context, streaming=True, gate=gate
                        )
                        task.risk = combine_risk(task.risk, streaming.risk)
                        task.risk_reasons = streaming.reasons
                    await self._emit(
                        task,
                        "answer.delta",
                        {
                            "delta": chunk,
                            "risk": task.risk,
                            "riskReasons": list(task.risk_reasons),
                        },
                    )
            if not self._is_current(task):
                self._stale_delta_suppressed += 1
                return
            final_assessment = assess_answer(task.text, context, streaming=False, gate=gate)
            final_risk = final_assessment.risk
            final_reasons = final_assessment.reasons
            if self._quality_checker is not None:
                report = self._quality_checker.check(task.text, context)
                if report.risk == "high" and self._quality_reviewer is not None:
                    report = await self._quality_reviewer.review(
                        question=task.question.text, answer=task.text, report=report
                    )
                task.quality = report.to_dict()
                for issue in report.issues:
                    self._quality_issues[issue] = self._quality_issues.get(issue, 0) + 1
                final_risk = combine_risk(report.risk_state, final_risk)
                if not final_reasons and report.issues:
                    final_reasons = tuple(report.issues)[:6]
                caveat = caveat_for(report)
                if caveat:
                    task.text += caveat
                    await self._emit(
                        task,
                        "answer.delta",
                        {
                            "delta": caveat,
                            "risk": final_risk,
                            "riskReasons": list(final_reasons),
                        },
                    )
            if task.review_rejected or "review_rejected_after_output" in task.risk_reasons:
                # 后台 Review 在已有输出后拒绝：不覆盖答案，但不得标记 SAFE。
                final_risk = combine_risk(final_risk, RISK_REVIEWING)
                if "review_rejected_after_output" not in final_reasons:
                    final_reasons = (*final_reasons, "review_rejected_after_output")[:6]
            task.risk = final_risk
            task.risk_reasons = final_reasons
            self._advance_question(task.question, QuestionState.ANSWERED)
            task.finish(TaskState.COMPLETED)
            self._completed += 1
            self._sync_history(task)
            completed_payload: dict[str, object] = {
                "answer": task.text,
                "finishReason": "stop",
                "usage": None,
                "risk": task.risk,
                "riskReasons": list(task.risk_reasons),
            }
            if task.provisional:
                # 已完成但仍未经过 ASR Final 确认：客户端继续按草稿展示，等待确认/撤销。
                completed_payload["draft"] = True
            await self._emit(task, "answer.completed", completed_payload)
        except asyncio.CancelledError:
            if task.state not in (TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED):
                self._advance_question(task.question, QuestionState.CANCELLED)
                task.finish(TaskState.CANCELLED)
                self._cancelled += 1
                self._sync_history(task)
                if task.provisional:
                    self._mark_history_revoked(task)
                cancelled_payload: dict[str, object] = {
                    "reason": self._cancel_reasons.get(task.request_id, "user_cancelled")
                }
                if task.provisional:
                    cancelled_payload["draft"] = True
                await self._emit(task, "answer.cancelled", cancelled_payload)
            raise
        except TimeoutError:
            if task.state not in (TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED):
                self._advance_question(task.question, QuestionState.FAILED)
                task.error = "timeout"
                task.error_retryable = True
                task.risk = RISK_FAILED
                task.risk_reasons = ()
                task.finish(TaskState.FAILED)
                self._failed += 1
                self._sync_history(task)
                await self._emit(
                    task,
                    "answer.failed",
                    {
                        "code": "timeout",
                        "message": "answer generation timed out",
                        "retryable": True,
                        "risk": RISK_FAILED,
                    },
                )
        except Exception as error:
            if task.state not in (TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED):
                self._advance_question(task.question, QuestionState.FAILED)
                code = str(getattr(error, "code", "") or type(error).__name__)
                retryable = bool(getattr(error, "retryable", False))
                task.error = code
                task.error_retryable = retryable
                task.risk = RISK_FAILED
                task.risk_reasons = ()
                task.finish(TaskState.FAILED)
                self._failed += 1
                self._sync_history(task)
                await self._emit(
                    task,
                    "answer.failed",
                    {
                        "code": code,
                        "message": "answer generation failed",
                        "retryable": retryable,
                        "risk": RISK_FAILED,
                    },
                )
        finally:
            self._handles.pop(task.request_id, None)
            self._cancel_review_task(task.request_id)
            if self._session_active.get(task.session_id) == task.request_id:
                self._session_active.pop(task.session_id, None)
            if self._latency is not None and task.state in (
                TaskState.COMPLETED,
                TaskState.CANCELLED,
                TaskState.FAILED,
            ):
                self._latency.mark_terminal(
                    task.request_id, task.state.value, draft=task.provisional
                )

    def _detection_of(self, task: AnswerTask) -> Detection:
        return Detection(
            is_question=True,
            question_type=task.question.question_type,
            confidence=task.question.confidence,
            text=task.question.text,
            normalized_text=task.question.normalized_text,
            reason="runtime",
            source=task.question.source,
            segment_id=task.question.segment_id,
            topic=_topic_of(task.question),
            topic_confidence=task.question.topic_confidence,
            language=task.question.language,
        )

    def _needs_review(self, task: AnswerTask) -> bool:
        """仅低置信度、疑似非问题或存在明显识别歧义的正常问题才需要后台复核。"""
        if task.provisional:
            return False
        question = task.question
        if question.confidence < self._review_threshold:
            return True
        if question.question_type in (QuestionType.STATEMENT, QuestionType.GENERAL):
            return True
        return len(question.normalized_text.strip()) < 4

    def _start_background_review(self, task: AnswerTask) -> None:
        if self._reviewer is None:
            return
        # 同一任务只保留一个复核请求；旧复核不覆盖新任务。
        existing = self._review_tasks.get(task.request_id)
        if existing is not None and not existing.done():
            return
        self._review_tasks[task.request_id] = asyncio.create_task(
            self._run_background_review(task), name=f"review-{task.request_id}"
        )

    async def _run_background_review(self, task: AnswerTask) -> None:
        try:
            detection = self._detection_of(task)
            outcome = await self._reviewer.review(question=task.question, detection=detection)
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        finally:
            self._review_tasks.pop(task.request_id, None)
        if not self._is_current(task) or task.state is not TaskState.RUNNING:
            # 已完成/已取消/已被新问题抢占：后台结果绝不覆盖已显示答案。
            self._background_review_stale += 1
            return
        if not self._reviewer.should_answer(outcome, detection):
            self._background_review_rejected += 1
            if not task.text.strip():
                await self.cancel(task.request_id, reason="review_rejected")
            else:
                task.review_rejected = True
                if "review_rejected_after_output" not in task.risk_reasons:
                    task.risk_reasons = (*task.risk_reasons, "review_rejected_after_output")[:6]
            return
        self._background_review_confirmed += 1
        if (
            outcome.decision in (ReviewStatus.CONFIRMED, ReviewStatus.UNCERTAIN)
            and outcome.question_type is not QuestionType.STATEMENT
            and outcome.question_type is not task.question.question_type
        ):
            task.question.question_type = outcome.question_type

    def _cancel_review_task(self, request_id: str) -> None:
        handle = self._review_tasks.pop(request_id, None)
        if handle is not None and handle is not asyncio.current_task() and not handle.done():
            handle.cancel()

    def _enrich_context(self, task: AnswerTask, context: AnswerContext) -> AnswerContext:
        """把会话历史（上一问/上一答/追问链）补进上下文；显式上下文优先。"""
        entries = self._history.get(task.session_id, [])
        current = next((e for e in entries if e.get("requestId") == task.request_id), None)
        parent_entry = self._find_parent_entry(task, entries)
        previous_answer_entry = None
        for entry in reversed(entries):
            if entry is current or entry.get("requestId") == task.request_id:
                continue
            if entry.get("answer"):
                previous_answer_entry = entry
                break
        updates: dict[str, object] = {}
        if not context.parent_question and parent_entry is not None:
            updates["parent_question"] = str(parent_entry.get("question") or "")
        if not context.recent_questions:
            others = [
                str(entry.get("question") or "")
                for entry in entries
                if entry is not current and entry.get("requestId") != task.request_id
            ]
            updates["recent_questions"] = tuple(others[-5:])
        if not context.previous_answer and previous_answer_entry is not None:
            updates["previous_answer"] = str(previous_answer_entry.get("answer") or "")[:2000]
        if not context.follow_up_chain and parent_entry is not None:
            chain = [str(item) for item in (parent_entry.get("chain") or [])]
            chain.append(str(parent_entry.get("question") or ""))
            updates["follow_up_chain"] = tuple(chain[-self._history_limit :])
        if task.answer_style:
            updates["answer_style_key"] = task.answer_style
            style_label = _style_text(task.answer_style)
            if style_label:
                updates["answer_style"] = style_label
        if (not context.question_topic or context.question_topic == "general") and task.question.topic:
            updates["question_topic"] = task.question.topic
        if (
            task.question.question_type is QuestionType.FOLLOW_UP
            and parent_entry is not None
            and context.question_topic in ("follow_up", "general")
        ):
            inherited = str(parent_entry.get("topic") or "general")
            if inherited and inherited != "follow_up":
                updates["question_topic"] = inherited
        if context.language == "zh" and task.question.language == "en":
            updates["language"] = "en"
        return dataclasses.replace(context, **updates) if updates else context

    @staticmethod
    def _find_parent_entry(task: AnswerTask, entries: list[dict[str, object]]) -> dict[str, object] | None:
        parent_id = task.question.parent_id
        if parent_id:
            for entry in reversed(entries):
                if entry.get("questionId") == parent_id and entry.get("requestId") != task.request_id:
                    return entry
        if task.parent_request_id:
            for entry in reversed(entries):
                if entry.get("requestId") == task.parent_request_id:
                    return entry
        if task.question.question_type is QuestionType.FOLLOW_UP:
            for entry in reversed(entries):
                if entry.get("requestId") != task.request_id:
                    return entry
        return None

    def _append_history(self, task: AnswerTask) -> None:
        entries = self._history.setdefault(task.session_id, [])
        parent_entry = self._find_parent_entry(task, entries)
        chain: list[str] = []
        if parent_entry is not None:
            chain = [str(item) for item in (parent_entry.get("chain") or [])]
            chain.append(str(parent_entry.get("question") or ""))
            chain = chain[-self._history_limit :]
        entries.append(
            {
                "questionId": task.question.id,
                "requestId": task.request_id,
                "question": task.question.text,
                "questionType": task.question.question_type.value,
                "topic": task.question.topic,
                "language": task.question.language,
                "answer": "",
                "state": "running",
                "style": task.answer_style or "natural",
                "parentQuestionId": task.question.parent_id,
                "chain": chain,
                "quality": None,
                "firstTokenMs": None,
                "risk": task.risk,
                "riskReasons": list(task.risk_reasons),
                "createdAt": task.created_at,
            }
        )
        if len(entries) > self._max_history:
            del entries[: len(entries) - self._max_history]

    def _sync_history(self, task: AnswerTask) -> None:
        for entry in self._history.get(task.session_id, []):
            if entry.get("requestId") == task.request_id:
                entry["answer"] = task.text
                entry["state"] = task.state.value
                entry["quality"] = task.quality
                entry["firstTokenMs"] = task.first_token_ms
                entry["questionType"] = task.question.question_type.value
                entry["risk"] = task.risk
                entry["riskReasons"] = list(task.risk_reasons)
                return

    def _mark_history_revoked(self, task: AnswerTask) -> None:
        """已撤销草稿不得在历史中保留为可用答案正文。"""
        for entry in self._history.get(task.session_id, []):
            if entry.get("requestId") == task.request_id:
                entry["answer"] = ""
                entry["state"] = TaskState.CANCELLED.value
                entry["revoked"] = True
                return

    def history(self, session_id: str, *, limit: int = 10) -> list[dict[str, object]]:
        """会话历史（按时间顺序，最多 limit 条）；不含密钥。"""
        entries = self._history.get(session_id, [])
        return [dict(entry) for entry in entries[-max(1, limit) :]]

    async def cancel(
        self,
        request_id: str,
        reason: str = "user_cancelled",
        *,
        draft_outcome: str | None = None,
    ) -> bool:
        task = self._tasks.get(request_id)
        if task is None or task.state in (TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED):
            return False
        started = asyncio.get_running_loop().time()
        self._cancel_reasons[request_id] = reason
        if reason == "superseded":
            self._superseded += 1
        handle = self._handles.get(request_id)
        if handle is not None and not handle.done():
            handle.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await handle
        if handle is not None and handle.done():
            # 任务在首次调度前就被取消时协程不会进入 finally，这里主动回收句柄引用。
            self._handles.pop(request_id, None)
        if task.state not in (TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED):
            self._advance_question(task.question, QuestionState.CANCELLED)
            task.finish(TaskState.CANCELLED)
            self._cancelled += 1
            self._sync_history(task)
            cancelled_payload: dict[str, object] = {"reason": reason}
            if task.provisional:
                cancelled_payload["draft"] = True
                self._mark_history_revoked(task)
            await self._emit(task, "answer.cancelled", cancelled_payload)
        if task.provisional:
            self._mark_history_revoked(task)
        self._cancel_review_task(request_id)
        if self._latency is not None:
            if task.provisional:
                if draft_outcome == "replaced":
                    self._latency.mark_draft_replaced(request_id)
                else:
                    self._latency.mark_draft_cancelled(request_id)
            self._latency.mark_terminal(request_id, task.state.value, draft=task.provisional)
        self._cancel_latency_ms.append(
            round((asyncio.get_running_loop().time() - started) * 1000, 1)
        )
        return True

    async def cancel_session(self, session_id: str) -> int:
        active = [
            task.request_id
            for task in self._tasks.values()
            if task.session_id == session_id
            and task.state not in (TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED)
        ]
        for request_id in active:
            await self.cancel(request_id, reason="session_stopped")
        return len(active)

    def status(self, request_id: str) -> dict[str, object] | None:
        task = self._tasks.get(request_id)
        if task is None:
            return None
        return {
            "requestId": task.request_id,
            "sessionId": task.session_id,
            "questionId": task.question.id,
            "questionType": task.question.question_type.value,
            "topic": task.question.topic,
            "generation": task.generation,
            "state": task.state.value,
            "sequence": task.sequence,
            "textLength": len(task.text),
            "error": task.error,
            "answerStyle": task.answer_style,
            "firstTokenMs": task.first_token_ms,
            "quality": task.quality,
            "risk": task.risk,
            "riskReasons": list(task.risk_reasons),
            "provisional": task.provisional,
            "retryable": task.error_retryable,
            "revoked": task.revoked,
        }

    def metrics(self) -> dict[str, object]:
        """运行时指标：首 Token / 取消延迟分位、旧答案覆盖计数（恒为 0）。"""
        return {
            "submitted": self._submitted,
            "completed": self._completed,
            "cancelled": self._cancelled,
            "failed": self._failed,
            "superseded": self._superseded,
            "firstTokenSamples": len(self._first_token_ms),
            "firstTokenP50Ms": round(percentile(self._first_token_ms, 50), 1),
            "firstTokenP95Ms": round(percentile(self._first_token_ms, 95), 1),
            "firstTokenCapacity": self._first_token_ms.maxlen,
            "cancelSamples": len(self._cancel_latency_ms),
            "cancelP50Ms": round(percentile(self._cancel_latency_ms, 50), 1),
            "cancelP95Ms": round(percentile(self._cancel_latency_ms, 95), 1),
            "cancelCapacity": self._cancel_latency_ms.maxlen,
            "oldAnswerOverwrites": 0,
            "staleDeltaSuppressed": self._stale_delta_suppressed,
            "reviewMode": self._review_mode,
            "reviewDeferred": self._review_deferred,
            "reviewSkipped": self._review_skipped,
            "backgroundReviewRejected": self._background_review_rejected,
            "backgroundReviewConfirmed": self._background_review_confirmed,
            "backgroundReviewStale": self._background_review_stale,
            "pendingBackgroundReviews": len(self._review_tasks),
            "provisionalSubmissions": self._provisional_submissions,
            "provisionalRevoked": self._provisional_revoked,
            "qualityIssues": dict(self._quality_issues),
            "trackedTasks": len(self._tasks),
            "trackedSessions": len(self._session_order),
            "historySessions": len(self._history),
        }

    def cleanup(self, *, keep: int = 100) -> int:
        terminal = [task for task in self._tasks.values() if task.state in (
            TaskState.COMPLETED,
            TaskState.CANCELLED,
            TaskState.FAILED,
        )]
        terminal.sort(key=lambda task: task.created_at)
        remove = terminal[: max(0, len(terminal) - keep)]
        for task in remove:
            self._tasks.pop(task.request_id, None)
            self._cancel_reasons.pop(task.request_id, None)
            key = (task.session_id, task.question.id)
            # 同一问题可能被重新生成（dedupe=False）映射到更新的任务，不能误删新映射。
            if self._question_requests.get(key) == task.request_id:
                self._question_requests.pop(key, None)
        for request_id in [rid for rid, handle in self._handles.items() if handle.done()]:
            self._handles.pop(request_id, None)
        return len(remove)

    def _touch_session(self, session_id: str) -> None:
        """按最近使用维护会话索引；超出 max_sessions 时淘汰最旧的非活跃会话。"""
        if session_id in self._session_order:
            self._session_order.remove(session_id)
        self._session_order.append(session_id)
        while len(self._session_order) > self._max_sessions:
            victim = next(
                (
                    candidate
                    for candidate in self._session_order
                    if candidate != session_id and candidate not in self._session_active
                ),
                None,
            )
            if victim is None:
                break
            self._forget_session(victim)

    def _forget_session(self, session_id: str) -> None:
        self._session_order = [item for item in self._session_order if item != session_id]
        self._history.pop(session_id, None)
        self._generations.pop(session_id, None)
        self._session_active.pop(session_id, None)
        for key in [key for key in self._question_requests if key[0] == session_id]:
            self._question_requests.pop(key, None)

    async def release_session(self, session_id: str) -> int:
        """会话结束（采集停止/切换）时取消活动任务并释放该会话的状态与历史。"""
        cancelled = await self.cancel_session(session_id)
        self._forget_session(session_id)
        return cancelled

    async def close(self) -> None:
        for session_id in list(self._session_active):
            await self.cancel_session(session_id)
        for handle in list(self._handles.values()):
            if not handle.done():
                handle.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await handle
        for request_id in [rid for rid, handle in self._handles.items() if handle.done()]:
            self._handles.pop(request_id, None)
        for handle in list(self._review_tasks.values()):
            if not handle.done():
                handle.cancel()
        self._review_tasks.clear()

    async def clear_all(self) -> int:
        """V2.1 数据治理：取消活动任务并清空内存中的任务、会话历史、问答映射与去重缓存。

        用于“一键清空用户数据”，避免只清 SQLite 而内存中仍保留回答正文/问题文本。
        """
        for session_id in list(self._session_active):
            await self.cancel_session(session_id)
        for handle in list(self._handles.values()):
            if not handle.done():
                handle.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await handle
        for handle in list(self._review_tasks.values()):
            if not handle.done():
                handle.cancel()
        self._review_tasks.clear()
        cleared = len(self._tasks)
        self._tasks.clear()
        self._handles.clear()
        self._generations.clear()
        self._session_order.clear()
        self._session_active.clear()
        self._question_requests.clear()
        self._history.clear()
        self._cancel_reasons.clear()
        self._recent_submissions.clear()
        return cleared

    def _is_current(self, task: AnswerTask) -> bool:
        return self._session_active.get(task.session_id) == task.request_id and self._generations.get(
            task.session_id
        ) == task.generation

    @staticmethod
    def _advance_question(question: Question, *targets: QuestionState) -> None:
        """按允许的迁移表推进问题状态；非法迁移静默跳过，不影响回答流程。"""
        from ..detection.state import ALLOWED  # 局部导入避免顶层循环依赖

        for target in targets:
            if target in ALLOWED.get(question.state, set()):
                question.transition(target)

    async def _emit(self, task: AnswerTask, event_type: str, payload: dict[str, object]) -> None:
        event = RuntimeEvent(
            type=event_type,
            session_id=task.session_id,
            request_id=task.request_id,
            question_id=task.question.id,
            generation=task.generation,
            sequence=task.next_sequence(),
            payload=payload,
        )
        try:
            await self._publish(event)
        except Exception:
            self.publish_errors += 1


def _style_text(key: str) -> str:
    from ..detection import resolve_style

    style = resolve_style(key)
    return f"{style.label}：{style.instruction}"


def _topic_of(question: Question) -> QuestionTopic:
    try:
        return QuestionTopic(question.topic)
    except ValueError:
        return QuestionTopic.GENERAL


async def _default_context(question: Question, _project_id: str | None) -> AnswerContext:
    return AnswerContext(
        question_id=question.id,
        question_text=question.text,
        question_type=question.question_type,
        question_topic=question.topic,
        language=question.language,
    )
