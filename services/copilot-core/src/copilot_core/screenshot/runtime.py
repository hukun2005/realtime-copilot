"""V2.2 独立 Screenshot Runtime：截图问答任务生命周期、并发隔离与取消。

该运行时与语音 ``AnswerRuntime`` 完全独立：
- 独立 requestId 空间（截图桌面端生成，且禁止重复 requestId 重复执行）；
- 独立任务表、状态机、取消、超时、受控重试、并发上限与有界历史；
- 不读写语音 AnswerRuntime 的 session/provisional/history 状态；
- 每个截图任务独立持有 ``ScreenshotAnswerContext``，追问/重新生成仅继承同一截图上下文。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .latency import ScreenshotLatencyTracker
from .models import (
    ImageValidationError,
    RecognitionError,
    RecognitionResult,
    ScreenshotImage,
    recognition_error_message,
    validate_screenshot_images,
)
from .programming import (
    DEFAULT_DETAIL_STYLE,
    DETAIL_STYLES,
    ProgrammingAnswerEngine,
    ScreenshotAnswerContext,
    resolve_target_language,
)

logger = logging.getLogger("copilot_core.screenshot.runtime")

SCREENSHOT_MODES = ("fullscreen", "display", "region", "follow_up")
_MAX_DELTA_CHARS = 4000
_REQUEST_ID_RE = re.compile(r"^req_[A-Za-z0-9_-]{8,64}$")


class ScreenshotState(StrEnum):
    IDLE = "idle"
    CAPTURING = "capturing"
    PREPROCESSING = "preprocessing"
    RECOGNIZING = "recognizing"
    ANSWERING = "answering"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    TIMEOUT = "timeout"


TERMINAL_STATES = frozenset(
    {ScreenshotState.COMPLETED, ScreenshotState.CANCELLED, ScreenshotState.FAILED, ScreenshotState.TIMEOUT}
)


class ScreenshotRuntimeError(RuntimeError):
    def __init__(self, code: str, message: str | None = None, *, retryable: bool = False) -> None:
        self.code = code
        self.message = message or _runtime_error_message(code)
        self.retryable = retryable
        super().__init__(self.message)


class ScreenshotBusyError(ScreenshotRuntimeError):
    def __init__(self, max_concurrent: int) -> None:
        super().__init__(
            "screenshot_busy",
            f"同时进行的截图任务已达上限（{max_concurrent}），请稍后再试",
            retryable=True,
        )
        self.max_concurrent = max_concurrent


@dataclass
class ScreenshotEvent:
    """内部截图事件；由 Core protocol 适配层转换为协议事件后广播。"""

    type: str
    request_id: str
    payload: dict[str, Any]
    ts: int


PublishFn = Callable[[ScreenshotEvent], Awaitable[None]]


@dataclass
class _ScreenshotTask:
    request_id: str
    mode: str
    created_at: int
    updated_at: int
    state: ScreenshotState = ScreenshotState.CAPTURING
    parent_request_id: str | None = None
    captured_at: int | None = None
    triggered_at: int | None = None
    recognition: RecognitionResult | None = None
    recognition_payload: dict[str, Any] | None = None
    answer: str = ""
    sequence: int = 0
    finish_reason: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    error_retryable: bool = False
    language: str | None = None
    detail_style: str = DEFAULT_DETAIL_STYLE
    answer_context: ScreenshotAnswerContext | None = None
    state_history: list[str] = field(default_factory=list)
    cancel_reason: str | None = None
    terminal_emitted: bool = False
    handle: asyncio.Task[None] | None = field(default=None, repr=False)

    def touch(self, now: int) -> None:
        self.updated_at = now


class ScreenshotRuntime:
    def __init__(
        self,
        *,
        recognizer: Any | None = None,
        answer_engine: ProgrammingAnswerEngine | None = None,
        publish: PublishFn | None = None,
        latency: ScreenshotLatencyTracker | None = None,
        max_concurrent: int = 3,
        max_tasks: int = 50,
        task_timeout_seconds: float = 120.0,
        max_retries: int = 1,
        retry_backoff_seconds: float = 0.0,
        wall_clock_ms: Callable[[], int] | None = None,
        language_preference: str | None = None,
        detail_style: str = DEFAULT_DETAIL_STYLE,
        answer_provider: str = "deepseek",
        answer_model: str | None = None,
    ) -> None:
        self._recognizer = recognizer
        self._answer_engine = answer_engine
        self._publish = publish
        self._latency = latency or ScreenshotLatencyTracker()
        self._max_concurrent = max(1, max_concurrent)
        self._max_tasks = max(max_tasks, self._max_concurrent)
        self._task_timeout_seconds = max(0.01, float(task_timeout_seconds))
        self._max_retries = max(0, max_retries)
        self._retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self._wall_clock_ms = wall_clock_ms or (lambda: int(time.time() * 1000))
        self._language_preference = language_preference
        self._detail_style = detail_style if detail_style in DETAIL_STYLES else DEFAULT_DETAIL_STYLE
        self._answer_provider = answer_provider
        self._answer_model = answer_model
        self._tasks: OrderedDict[str, _ScreenshotTask] = OrderedDict()
        self._publish_lock = asyncio.Lock()
        self._counters = {"submitted": 0, "completed": 0, "cancelled": 0, "failed": 0, "timeout": 0}
        self._closed = False

    # ------------------------------------------------------------------ 查询/生命周期
    def _now(self) -> int:
        return int(self._wall_clock_ms())

    def active_count(self) -> int:
        return sum(1 for task in self._tasks.values() if task.state not in TERMINAL_STATES)

    def _active_tasks(self) -> list[_ScreenshotTask]:
        return [task for task in self._tasks.values() if task.state not in TERMINAL_STATES]

    def status(self, request_id: str) -> dict[str, Any] | None:
        task = self._tasks.get(request_id)
        return self._snapshot(task) if task is not None else None

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        capped = max(1, min(50, int(limit)))
        tasks = list(self._tasks.values())[-capped:]
        return [self._snapshot(task) for task in reversed(tasks)]

    def metrics(self) -> dict[str, Any]:
        return {
            "active": self.active_count(),
            "tasks": len(self._tasks),
            "maxConcurrent": self._max_concurrent,
            "maxTasks": self._max_tasks,
            "taskTimeoutSeconds": self._task_timeout_seconds,
            "maxRetries": self._max_retries,
            "counters": dict(self._counters),
        }

    async def wait(self, request_id: str, wait_seconds: float | None = None) -> dict[str, Any] | None:
        task = self._tasks.get(request_id)
        if task is None:
            return None
        handle = task.handle
        if handle is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(handle, return_exceptions=True), timeout=wait_seconds)
        return self.status(request_id)

    async def close(self) -> None:
        self._closed = True
        handles: list[asyncio.Task[None]] = []
        for task in self._active_tasks():
            if task.handle is not None:
                task.handle.cancel()
                handles.append(task.handle)
            task.state = ScreenshotState.CANCELLED
            task.terminal_emitted = True
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
        self._tasks.clear()
        self._latency.clear()

    async def clear_all(self) -> int:
        """用户数据清理：取消全部活动任务并清空任务/性能样本。"""
        handles: list[asyncio.Task[None]] = []
        for task in self._active_tasks():
            if task.handle is not None:
                task.handle.cancel()
                handles.append(task.handle)
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
        removed = len(self._tasks)
        self._tasks.clear()
        self._latency.clear()
        return removed

    def clear_history(self) -> int:
        terminal_ids = [rid for rid, task in self._tasks.items() if task.state in TERMINAL_STATES]
        for rid in terminal_ids:
            self._tasks.pop(rid, None)
        return len(terminal_ids)

    def _snapshot(self, task: _ScreenshotTask) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "requestId": task.request_id,
            "mode": task.mode,
            "state": task.state.value,
            "answer": task.answer,
            "sequence": task.sequence,
            "detailStyle": task.detail_style,
            "language": task.language,
            "createdAt": task.created_at,
            "updatedAt": task.updated_at,
            "stateHistory": list(task.state_history),
            "active": task.state not in TERMINAL_STATES,
        }
        if task.parent_request_id is not None:
            snapshot["parentRequestId"] = task.parent_request_id
        if task.captured_at is not None:
            snapshot["capturedAt"] = task.captured_at
        if task.triggered_at is not None:
            snapshot["triggeredAt"] = task.triggered_at
        if task.recognition_payload is not None:
            snapshot["recognition"] = task.recognition_payload
        if task.finish_reason is not None:
            snapshot["finishReason"] = task.finish_reason
        if task.error_code is not None:
            snapshot["error"] = {
                "code": task.error_code,
                "message": task.error_message or _runtime_error_message(task.error_code),
                "retryable": task.error_retryable,
            }
        return snapshot

    # ------------------------------------------------------------------ 事件/状态
    async def _emit(self, event_type: str, request_id: str, payload: dict[str, Any]) -> None:
        event = ScreenshotEvent(type=event_type, request_id=request_id, payload=payload, ts=self._now())
        if self._publish is None:
            return
        async with self._publish_lock:
            try:
                await self._publish(event)
            except Exception:
                logger.warning("screenshot publish failed", extra={"type": event_type, "requestId": request_id})

    async def _transition(
        self,
        task: _ScreenshotTask,
        state: ScreenshotState,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if task.state in TERMINAL_STATES:
            return
        task.state = state
        task.touch(self._now())
        task.state_history.append(state.value)
        payload: dict[str, Any] = {"state": state.value}
        if task.language:
            payload["language"] = task.language
        if extra:
            payload.update(extra)
        await self._emit("screenshot.state", task.request_id, payload)

    def _evict_tasks(self) -> None:
        while len(self._tasks) > self._max_tasks:
            victim = next(
                (rid for rid, task in self._tasks.items() if task.state in TERMINAL_STATES),
                None,
            )
            if victim is None:
                break
            self._tasks.pop(victim, None)

    def _new_request_id(self) -> str:
        return f"req_{uuid.uuid4().hex}"

    def _validate_request_id(self, request_id: str) -> str:
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.match(request_id):
            raise ScreenshotRuntimeError("invalid_request_id", "requestId 格式无效")
        return request_id

    def _resolve_style(self, style: str | None) -> str:
        if style is None:
            return self._detail_style
        normalized = str(style).strip().lower()
        if normalized not in DETAIL_STYLES:
            raise ScreenshotRuntimeError("unknown_style", "不支持的截图回答风格")
        return normalized

    def _mode(self, mode: str | None) -> str:
        value = str(mode or "region").strip().lower()
        if value not in ("fullscreen", "display", "region"):
            raise ScreenshotRuntimeError("invalid_mode", "不支持的截图模式")
        return value

    def _check_capacity(self) -> None:
        if self._closed:
            raise ScreenshotRuntimeError("runtime_closed", "截图服务正在关闭", retryable=True)
        if self.active_count() >= self._max_concurrent:
            raise ScreenshotBusyError(self._max_concurrent)

    # ------------------------------------------------------------------ 公共入口
    async def analyze(
        self,
        images: Sequence[ScreenshotImage],
        *,
        request_id: str | None = None,
        mode: str = "region",
        captured_at: int | None = None,
        triggered_at: int | None = None,
        language_preference: str | None = None,
        style: str | None = None,
        force_vision: bool = False,
    ) -> str:
        resolved_mode = self._mode(mode)
        resolved_style = self._resolve_style(style)
        request_id = self._validate_request_id(request_id) if request_id else self._new_request_id()
        existing = self._tasks.get(request_id)
        if existing is not None:
            # 相同 requestId 不重复执行，也不覆盖原任务。
            return existing.request_id
        try:
            validate_screenshot_images(list(images))
        except ImageValidationError as exc:
            raise ScreenshotRuntimeError(exc.code, exc.message) from exc
        self._check_capacity()
        now = self._now()
        task = _ScreenshotTask(
            request_id=request_id,
            mode=resolved_mode,
            created_at=now,
            updated_at=now,
            captured_at=captured_at,
            triggered_at=triggered_at,
            detail_style=resolved_style,
        )
        task.state_history.append(ScreenshotState.CAPTURING.value)
        self._tasks[request_id] = task
        self._counters["submitted"] += 1
        self._evict_tasks()
        image_list = list(images)
        self._latency.mark_triggered(
            request_id,
            at_ms=triggered_at if triggered_at is not None else now,
            mode=resolved_mode,
        )
        self._latency.mark_captured(request_id, at_ms=captured_at if captured_at is not None else now)
        await self._emit(
            "screenshot.started",
            request_id,
            _started_payload(
                mode=resolved_mode,
                captured_at=captured_at,
                triggered_at=triggered_at,
                image_count=len(image_list),
            ),
        )
        await self._transition(task, ScreenshotState.PREPROCESSING)
        self._latency.mark_preprocessing_done(request_id)
        task.handle = asyncio.create_task(
            self._run_analysis(task, image_list, language_preference, force_vision),
            name=f"screenshot:{request_id}",
        )
        return request_id

    async def cancel(self, request_id: str, reason: str = "user_cancelled") -> bool:
        task = self._tasks.get(request_id)
        if task is None or task.state in TERMINAL_STATES:
            return False
        clean_reason = (reason or "user_cancelled")[:128]
        task.cancel_reason = clean_reason
        task.state = ScreenshotState.CANCELLED
        task.state_history.append(ScreenshotState.CANCELLED.value)
        task.finish_reason = "cancelled"
        task.terminal_emitted = True
        task.touch(self._now())
        self._counters["cancelled"] += 1
        self._latency.mark_cancelled(request_id)
        handle = task.handle
        task.handle = None
        if handle is not None and not handle.done():
            handle.cancel()
        self._evict_tasks()
        await self._emit("screenshot.cancelled", request_id, {"reason": clean_reason})
        return True

    async def cancel_all(self, reason: str = "shutdown") -> int:
        count = 0
        for request_id in list(self._tasks):
            if await self.cancel(request_id, reason=reason):
                count += 1
        return count

    async def follow_up(
        self,
        parent_request_id: str,
        question: str,
        *,
        request_id: str | None = None,
        style: str | None = None,
    ) -> str:
        question_text = str(question or "").strip()
        if not question_text:
            raise ScreenshotRuntimeError("question_required", "请输入追问内容")
        if len(question_text) > 2000:
            question_text = question_text[:2000]
        parent = self._tasks.get(parent_request_id)
        if parent is None:
            raise ScreenshotRuntimeError("screenshot_not_found", "截图任务不存在或已被清理")
        if parent.recognition is None:
            raise ScreenshotRuntimeError("screenshot_not_ready", "截图题目尚未识别完成，无法追问")
        if parent.state != ScreenshotState.COMPLETED:
            raise ScreenshotRuntimeError("screenshot_not_completed", "当前截图任务尚未完成，无法追问")
        engine = self._answer_engine
        if engine is None:
            raise ScreenshotRuntimeError("answer_runtime_unavailable", retryable=True)
        child_id = self._validate_request_id(request_id) if request_id else self._new_request_id()
        if child_id in self._tasks:
            return child_id
        self._check_capacity()
        resolved_style = self._resolve_style(style if style is not None else parent.detail_style)
        parent_context = parent.answer_context or engine.create_context(
            parent.request_id,
            parent.recognition,
            language_preference=parent.language,
            style=resolved_style,
        )
        parent.answer_context = parent_context
        child_context = ScreenshotAnswerContext(
            request_id=child_id,
            recognition=parent.recognition,
            target_language=parent_context.target_language,
            primary_answer=parent_context.primary_answer,
            follow_ups=list(parent_context.follow_ups),
        )
        now = self._now()
        task = _ScreenshotTask(
            request_id=child_id,
            mode="follow_up",
            created_at=now,
            updated_at=now,
            parent_request_id=parent.request_id,
            state=ScreenshotState.CAPTURING,
            recognition=parent.recognition,
            recognition_payload=parent.recognition_payload or parent.recognition.to_dict(),
            language=child_context.target_language,
            detail_style=resolved_style,
            answer_context=child_context,
        )
        task.state_history.append(ScreenshotState.CAPTURING.value)
        self._tasks[child_id] = task
        self._counters["submitted"] += 1
        self._evict_tasks()
        self._latency.ensure(child_id, mode="follow_up")
        self._latency.mark_triggered(child_id, at_ms=now, mode="follow_up")
        await self._emit(
            "screenshot.started",
            child_id,
            _started_payload(mode="follow_up", parent_request_id=parent.request_id),
        )
        await self._emit(
            "screenshot.recognition",
            child_id,
            {"recognition": task.recognition_payload},
        )
        await self._transition(task, ScreenshotState.ANSWERING)
        self._latency.mark_answer_started(
            child_id,
            provider=self._answer_provider,
            model=self._answer_model,
        )

        def stream_factory() -> AsyncIterator[str]:
            return engine.stream_follow_up(
                ScreenshotAnswerContext(
                    request_id=child_id,
                    recognition=parent.recognition,
                    target_language=child_context.target_language,
                    primary_answer=child_context.primary_answer,
                    follow_ups=list(child_context.follow_ups),
                ),
                question_text,
                style=resolved_style,
            )

        def on_success(completed_task: _ScreenshotTask) -> None:
            parent_context.record_follow_up(question_text, completed_task.answer)
            child_context.record_follow_up(question_text, completed_task.answer)

        task.handle = asyncio.create_task(
            self._run_answer_only(task, stream_factory, on_success),
            name=f"screenshot:{child_id}",
        )
        return child_id

    async def regenerate(
        self,
        parent_request_id: str,
        *,
        request_id: str | None = None,
        style: str | None = None,
        language_preference: str | None = None,
    ) -> str:
        parent = self._tasks.get(parent_request_id)
        if parent is None:
            raise ScreenshotRuntimeError("screenshot_not_found", "截图任务不存在或已被清理")
        if parent.recognition is None:
            raise ScreenshotRuntimeError("screenshot_not_ready", "截图题目尚未识别完成，无法重新生成")
        engine = self._answer_engine
        if engine is None:
            raise ScreenshotRuntimeError("answer_runtime_unavailable", retryable=True)
        child_id = self._validate_request_id(request_id) if request_id else self._new_request_id()
        if child_id in self._tasks:
            return child_id
        self._check_capacity()
        resolved_style = self._resolve_style(style if style is not None else parent.detail_style)
        preference = language_preference if language_preference is not None else parent.language
        context = engine.create_context(
            child_id,
            parent.recognition,
            language_preference=preference,
            style=resolved_style,
        )
        now = self._now()
        task = _ScreenshotTask(
            request_id=child_id,
            mode=parent.mode,
            created_at=now,
            updated_at=now,
            parent_request_id=parent.request_id,
            state=ScreenshotState.CAPTURING,
            recognition=parent.recognition,
            recognition_payload=parent.recognition_payload or parent.recognition.to_dict(),
            language=context.target_language,
            detail_style=resolved_style,
            answer_context=context,
        )
        task.state_history.append(ScreenshotState.CAPTURING.value)
        self._tasks[child_id] = task
        self._counters["submitted"] += 1
        self._evict_tasks()
        self._latency.ensure(child_id, mode=parent.mode)
        self._latency.mark_triggered(child_id, at_ms=now, mode=parent.mode)
        await self._emit(
            "screenshot.started",
            child_id,
            _started_payload(mode=parent.mode, parent_request_id=parent.request_id),
        )
        await self._emit(
            "screenshot.recognition",
            child_id,
            {"recognition": task.recognition_payload},
        )
        await self._transition(task, ScreenshotState.ANSWERING)
        self._latency.mark_answer_started(
            child_id,
            provider=self._answer_provider,
            model=self._answer_model,
        )

        def stream_factory() -> AsyncIterator[str]:
            return engine.stream_answer(
                parent.recognition,
                language_preference=preference,
                style=resolved_style,
            )

        def on_success(completed_task: _ScreenshotTask) -> None:
            context.record_primary_answer(completed_task.answer)

        task.handle = asyncio.create_task(
            self._run_answer_only(task, stream_factory, on_success),
            name=f"screenshot:{child_id}",
        )
        return child_id

    # ------------------------------------------------------------------ 任务执行
    async def _recognize_with_retry(
        self,
        task: _ScreenshotTask,
        images: list[ScreenshotImage],
        force_vision: bool,
    ) -> RecognitionResult:
        recognizer = self._recognizer
        if recognizer is None:
            raise RecognitionError("ocr_not_configured")
        attempts_allowed = 1 + self._max_retries
        attempt = 0
        while True:
            attempt += 1
            if task.state in TERMINAL_STATES:
                raise asyncio.CancelledError
            if attempt > 1:
                await self._transition(task, ScreenshotState.RECOGNIZING, {"attempt": attempt})
            try:
                return await recognizer.recognize(images, force_vision=force_vision)
            except RecognitionError as exc:
                if not exc.retryable or attempt >= attempts_allowed:
                    raise
                if self._retry_backoff_seconds > 0:
                    await asyncio.sleep(self._retry_backoff_seconds)

    async def _run_analysis(
        self,
        task: _ScreenshotTask,
        images: list[ScreenshotImage],
        language_preference: str | None,
        force_vision: bool,
    ) -> None:
        try:
            async with asyncio.timeout(self._task_timeout_seconds):
                await self._transition(task, ScreenshotState.RECOGNIZING, {"attempt": 1})
                recognition = await self._recognize_with_retry(task, images, force_vision)
                self._ensure_active(task)
                task.recognition = recognition
                task.recognition_payload = recognition.to_dict()
                self._latency.mark_recognition(
                    task.request_id,
                    ocr_ms=recognition.ocr_latency_ms,
                    vision_ms=recognition.vision_latency_ms,
                )
                engine = self._answer_engine
                preference = (
                    language_preference if language_preference is not None else self._language_preference
                )
                if engine is not None:
                    context = engine.create_context(
                        task.request_id,
                        recognition,
                        language_preference=preference,
                        style=task.detail_style,
                    )
                    task.answer_context = context
                    task.language = context.target_language
                else:
                    task.language = resolve_target_language(recognition, preference=preference)
                await self._emit("screenshot.recognition", task.request_id, {"recognition": task.recognition_payload})
                if engine is None:
                    raise ScreenshotRuntimeError("answer_runtime_unavailable", retryable=True)
                await self._transition(task, ScreenshotState.ANSWERING, {"language": task.language})
                self._latency.mark_answer_started(
                    task.request_id,
                    provider=self._answer_provider,
                    model=self._answer_model,
                )
                stream = engine.stream_answer(
                    recognition,
                    language_preference=preference,
                    style=task.detail_style,
                )
                await self._consume_stream(task, stream)
                self._ensure_active(task)
                if task.answer_context is not None:
                    task.answer_context.record_primary_answer(task.answer)
                await self._complete(task)
        except asyncio.CancelledError:
            if not task.terminal_emitted:
                await self._finalize_cancelled(task, task.cancel_reason or "cancelled")
        except TimeoutError:
            if not task.terminal_emitted:
                await self._finalize_failure(task, "timeout", recognition_error_message("timeout"), True, is_timeout=True)
        except RecognitionError as exc:
            if not task.terminal_emitted:
                await self._finalize_failure(
                    task,
                    exc.code,
                    exc.message,
                    exc.retryable,
                    is_timeout=exc.code == "timeout",
                )
        except ScreenshotRuntimeError as exc:
            if not task.terminal_emitted:
                await self._finalize_failure(task, exc.code, exc.message, exc.retryable)
        except Exception as exc:
            if not task.terminal_emitted:
                code = str(getattr(exc, "code", "") or "screenshot_failed")[:64]
                retryable = bool(getattr(exc, "retryable", False))
                await self._finalize_failure(task, code, _runtime_error_message(code), retryable)
        finally:
            task.handle = None
            self._evict_tasks()

    async def _run_answer_only(
        self,
        task: _ScreenshotTask,
        stream_factory: Callable[[], AsyncIterator[str]],
        on_success: Callable[[_ScreenshotTask], None] | None,
    ) -> None:
        try:
            async with asyncio.timeout(self._task_timeout_seconds):
                await self._consume_stream(task, stream_factory())
                self._ensure_active(task)
                if on_success is not None:
                    on_success(task)
                await self._complete(task)
        except asyncio.CancelledError:
            if not task.terminal_emitted:
                await self._finalize_cancelled(task, task.cancel_reason or "cancelled")
        except TimeoutError:
            if not task.terminal_emitted:
                await self._finalize_failure(task, "timeout", recognition_error_message("timeout"), True, is_timeout=True)
        except RecognitionError as exc:
            if not task.terminal_emitted:
                await self._finalize_failure(task, exc.code, exc.message, exc.retryable)
        except ScreenshotRuntimeError as exc:
            if not task.terminal_emitted:
                await self._finalize_failure(task, exc.code, exc.message, exc.retryable)
        except Exception as exc:
            if not task.terminal_emitted:
                code = str(getattr(exc, "code", "") or "screenshot_failed")[:64]
                retryable = bool(getattr(exc, "retryable", False))
                await self._finalize_failure(task, code, _runtime_error_message(code), retryable)
        finally:
            task.handle = None
            self._evict_tasks()

    async def _consume_stream(self, task: _ScreenshotTask, stream: AsyncIterator[str]) -> None:
        first_content = False
        async for chunk in stream:
            self._ensure_active(task)
            if not isinstance(chunk, str) or not chunk:
                continue
            if not first_content and chunk.strip():
                first_content = True
                self._latency.mark_first_token(task.request_id)
            for offset in range(0, len(chunk), _MAX_DELTA_CHARS):
                piece = chunk[offset : offset + _MAX_DELTA_CHARS]
                if not piece:
                    continue
                self._ensure_active(task)
                task.answer += piece
                task.sequence += 1
                task.touch(self._now())
                await self._emit(
                    "screenshot.delta",
                    task.request_id,
                    {"delta": piece, "sequence": task.sequence},
                )

    def _ensure_active(self, task: _ScreenshotTask) -> None:
        if task.state in TERMINAL_STATES:
            raise asyncio.CancelledError

    async def _complete(self, task: _ScreenshotTask) -> None:
        if task.state in TERMINAL_STATES:
            return
        task.finish_reason = "stop"
        task.state = ScreenshotState.COMPLETED
        task.state_history.append(ScreenshotState.COMPLETED.value)
        task.terminal_emitted = True
        task.touch(self._now())
        self._counters["completed"] += 1
        self._latency.mark_completed(task.request_id)
        payload: dict[str, Any] = {
            "answer": task.answer,
            "finishReason": "stop",
            "sequence": max(1, task.sequence),
            "detailStyle": task.detail_style,
        }
        if task.language:
            payload["language"] = task.language
        await self._emit("screenshot.completed", task.request_id, payload)

    async def _finalize_cancelled(self, task: _ScreenshotTask, reason: str) -> None:
        if task.state in TERMINAL_STATES:
            return
        clean_reason = (reason or "cancelled")[:128]
        task.state = ScreenshotState.CANCELLED
        task.state_history.append(ScreenshotState.CANCELLED.value)
        task.finish_reason = "cancelled"
        task.terminal_emitted = True
        task.touch(self._now())
        self._counters["cancelled"] += 1
        self._latency.mark_cancelled(task.request_id)
        self._evict_tasks()
        await self._emit("screenshot.cancelled", task.request_id, {"reason": clean_reason})

    async def _finalize_failure(
        self,
        task: _ScreenshotTask,
        code: str,
        message: str,
        retryable: bool,
        *,
        is_timeout: bool = False,
    ) -> None:
        if task.state in TERMINAL_STATES:
            return
        state = ScreenshotState.TIMEOUT if is_timeout or code == "timeout" else ScreenshotState.FAILED
        clean_code = str(code or "screenshot_failed")[:64]
        clean_message = str(message or _runtime_error_message(clean_code))[:500]
        task.state = state
        task.state_history.append(state.value)
        task.finish_reason = "timeout" if state == ScreenshotState.TIMEOUT else "error"
        task.error_code = clean_code
        task.error_message = clean_message
        task.error_retryable = retryable
        task.terminal_emitted = True
        task.touch(self._now())
        if state == ScreenshotState.TIMEOUT:
            self._counters["timeout"] += 1
            self._latency.mark_timeout(task.request_id)
        else:
            self._counters["failed"] += 1
            self._latency.mark_failed(task.request_id, clean_code)
        self._evict_tasks()
        await self._emit(
            "screenshot.failed",
            task.request_id,
            {"code": clean_code, "message": clean_message, "retryable": retryable},
        )


def _started_payload(
    *,
    mode: str,
    captured_at: int | None = None,
    triggered_at: int | None = None,
    image_count: int | None = None,
    parent_request_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"mode": mode}
    if captured_at is not None:
        payload["capturedAt"] = int(captured_at)
    if triggered_at is not None:
        payload["triggeredAt"] = int(triggered_at)
    if image_count is not None:
        payload["imageCount"] = int(image_count)
    if parent_request_id is not None:
        payload["parentRequestId"] = parent_request_id
    return payload


_RUNTIME_MESSAGES = {
    "screenshot_busy": "同时进行的截图任务已达上限，请稍后再试",
    "invalid_request_id": "请求标识无效",
    "invalid_mode": "不支持的截图模式",
    "unknown_style": "不支持的截图回答风格",
    "answer_runtime_unavailable": "回答模型未配置，请先配置 DeepSeek API Key",
    "question_required": "请输入追问内容",
    "screenshot_not_found": "截图任务不存在或已被清理",
    "screenshot_not_ready": "截图题目尚未识别完成",
    "screenshot_not_completed": "当前截图任务尚未完成，无法追问",
    "runtime_closed": "截图服务正在关闭",
    "screenshot_failed": "截图问答失败，请稍后重试",
}


def _runtime_error_message(code: str) -> str:
    if code in _RUNTIME_MESSAGES:
        return _RUNTIME_MESSAGES[code]
    message = recognition_error_message(code)
    if message.startswith("图片识别失败（"):
        return "截图问答失败，请稍后重试"
    return message
