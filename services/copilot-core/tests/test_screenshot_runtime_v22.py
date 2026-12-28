"""V2.2 PR4：ScreenshotRuntime 生命周期、并发/取消/重试/超时与语音隔离测试。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from copilot_core.answering import AnswerRuntime, RuntimeEvent
from copilot_core.detection import QuestionEngine
from copilot_core.screenshot import (
    ProgrammingAnswerEngine,
    RecognitionError,
    RecognitionResult,
    ScreenshotImage,
    ScreenshotLatencyTracker,
    ScreenshotRuntime,
    ScreenshotRuntimeError,
    to_protocol_event,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-image-bytes"


def make_image(image_id: str = "img_1") -> list[ScreenshotImage]:
    return [ScreenshotImage(image_id=image_id, mime_type="image/png", data=PNG_BYTES)]


def make_recognition(*, language: str | None = "python") -> RecognitionResult:
    return RecognitionResult(
        question_text="给定整数数组 nums 和目标值 target，返回和为目标值的两个数的下标。",
        programming_language=language,
        requirements=["返回两个下标"],
        constraints=["2 <= n <= 10^5"],
        input_format="第一行 n 和 target",
        output_format="输出两个下标",
        examples=["nums = [2,7,11,15], target = 9 -> [0,1]"],
        confidence=0.95,
        source="ocr",
        ocr_latency_ms=12.5,
    )


class FakeRecognizer:
    def __init__(
        self,
        *,
        result: RecognitionResult | None = None,
        error: RecognitionError | None = None,
        failures_before_success: int = 0,
        retryable_error: RecognitionError | None = None,
        delay: float = 0.0,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.result = result or make_recognition()
        self.error = error
        self.failures_before_success = failures_before_success
        self.retryable_error = retryable_error
        self.delay = delay
        self.gate = gate
        self.calls = 0

    async def recognize(
        self,
        images: list[ScreenshotImage],
        *,
        force_vision: bool = False,
    ) -> RecognitionResult:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.retryable_error is not None and self.calls <= self.failures_before_success:
            raise self.retryable_error
        if self.error is not None:
            raise self.error
        return self.result


class StreamRecorder:
    def __init__(self, *, terminal_types: tuple[str, ...] = ("screenshot.completed", "screenshot.cancelled", "screenshot.failed")) -> None:
        self.events: list[Any] = []
        self.terminal_types = terminal_types
        self.terminal = asyncio.Event()

    async def publish(self, event: Any) -> None:
        self.events.append(event)
        if event.type in self.terminal_types:
            self.terminal.set()

    def types(self, request_id: str | None = None) -> list[str]:
        return [
            event.type
            for event in self.events
            if request_id is None or event.request_id == request_id
        ]

    def of(self, request_id: str, event_type: str | None = None) -> list[Any]:
        return [
            event
            for event in self.events
            if event.request_id == request_id and (event_type is None or event.type == event_type)
        ]


def make_engine(
    chunks: list[str] | None = None,
    *,
    delay: float = 0.0,
    gate: asyncio.Event | None = None,
    hang: bool = False,
    seen: list[list[dict[str, str]]] | None = None,
) -> ProgrammingAnswerEngine:
    payload = chunks or ["## 1. 题目理解\n", "返回两个下标。", "\n## 2. 解题思路\n", "使用哈希表。"]

    async def stream(messages: list[dict[str, str]], *, max_tokens: int, temperature: float) -> AsyncIterator[str]:
        if seen is not None:
            seen.append(messages)
        if gate is not None:
            await gate.wait()
        if hang:
            await asyncio.sleep(60)
            return
        for chunk in payload:
            if delay:
                await asyncio.sleep(delay)
            yield chunk

    return ProgrammingAnswerEngine(stream=stream)


async def wait_terminal(runtime: ScreenshotRuntime, request_id: str) -> dict[str, Any]:
    result = await runtime.wait(request_id, wait_seconds=2.0)
    assert result is not None
    assert result["state"] in ("completed", "cancelled", "failed", "timeout")
    return result


async def test_complete_lifecycle_emits_ordered_events() -> None:
    recorder = StreamRecorder()
    runtime = ScreenshotRuntime(recognizer=FakeRecognizer(), answer_engine=make_engine(), publish=recorder.publish)
    request_id = await runtime.analyze(make_image(), mode="region", captured_at=1000, triggered_at=900)
    status = await wait_terminal(runtime, request_id)

    assert status["state"] == "completed"
    assert status["answer"].startswith("## 1. 题目理解")
    assert status["language"] == "python"
    assert status["stateHistory"] == ["capturing", "preprocessing", "recognizing", "answering", "completed"]
    types = recorder.types(request_id)
    assert types[0] == "screenshot.started"
    assert types[-1] == "screenshot.completed"
    assert "screenshot.state" in types
    assert "screenshot.recognition" in types
    assert "screenshot.delta" in types
    started = recorder.of(request_id, "screenshot.started")[0]
    assert started.payload["mode"] == "region"
    assert started.payload["capturedAt"] == 1000
    assert started.payload["triggeredAt"] == 900
    completed = recorder.of(request_id, "screenshot.completed")[0]
    assert completed.payload["answer"] == status["answer"]
    assert completed.payload["finishReason"] == "stop"
    deltas = recorder.of(request_id, "screenshot.delta")
    assert [event.payload["sequence"] for event in deltas] == list(range(1, len(deltas) + 1))
    assert "".join(event.payload["delta"] for event in deltas) == status["answer"]
    # 协议适配层可转换为合法的协议事件。
    protocol_event = to_protocol_event(started)
    assert protocol_event.type == "screenshot.started"
    assert protocol_event.request_id is not None
    assert protocol_event.request_id.root == request_id


async def test_duplicate_request_id_is_not_executed_twice() -> None:
    recognizer = FakeRecognizer(gate=asyncio.Event())
    runtime = ScreenshotRuntime(recognizer=recognizer, answer_engine=make_engine())
    request_id = "req_duplicate_0001"
    first = await runtime.analyze(make_image(), request_id=request_id)
    second = await runtime.analyze(make_image(), request_id=request_id)
    assert first == second == request_id
    recognizer.gate.set()
    await wait_terminal(runtime, request_id)
    assert recognizer.calls == 1
    assert runtime.metrics()["counters"]["submitted"] == 1


async def test_new_capture_does_not_overwrite_previous_request() -> None:
    gate = asyncio.Event()
    runtime = ScreenshotRuntime(
        recognizer=FakeRecognizer(gate=gate),
        answer_engine=make_engine(["answer-1"]),
    )
    first = await runtime.analyze(make_image("img_a"), request_id="req_first_00001")
    second = await runtime.analyze(make_image("img_b"), request_id="req_second_0001")
    gate.set()
    await wait_terminal(runtime, first)
    await wait_terminal(runtime, second)
    assert runtime.status(first)["answer"] == "answer-1"
    assert runtime.status(second)["answer"] == "answer-1"
    assert first in {item["requestId"] for item in runtime.history()}
    assert second in {item["requestId"] for item in runtime.history()}


async def test_concurrency_cap_rejects_extra_tasks_and_recovers() -> None:
    gate = asyncio.Event()
    recognizer = FakeRecognizer(gate=gate)
    runtime = ScreenshotRuntime(recognizer=recognizer, answer_engine=make_engine(), max_concurrent=2)
    first = await runtime.analyze(make_image(), request_id="req_busy_000001")
    second = await runtime.analyze(make_image(), request_id="req_busy_000002")
    with pytest.raises(ScreenshotRuntimeError) as info:
        await runtime.analyze(make_image(), request_id="req_busy_000003")
    assert info.value.code == "screenshot_busy"
    assert runtime.active_count() == 2

    # 取消一个任务后释放并发槽位。
    assert await runtime.cancel(first) is True
    third = await runtime.analyze(make_image(), request_id="req_busy_000003")
    gate.set()
    await wait_terminal(runtime, second)
    await wait_terminal(runtime, third)
    assert runtime.status(first)["state"] == "cancelled"
    assert runtime.status(second)["state"] == "completed"
    assert runtime.status(third)["state"] == "completed"


async def test_cancel_single_task_emits_cancelled_once() -> None:
    gate = asyncio.Event()
    recorder = StreamRecorder()
    runtime = ScreenshotRuntime(
        recognizer=FakeRecognizer(gate=gate),
        answer_engine=make_engine(delay=0.02),
        publish=recorder.publish,
    )
    request_id = await runtime.analyze(make_image())
    await asyncio.sleep(0)
    assert await runtime.cancel(request_id, reason="user_cancelled") is True
    status = await wait_terminal(runtime, request_id)
    assert status["state"] == "cancelled"
    assert status["stateHistory"][-1] == "cancelled"
    assert recorder.types(request_id).count("screenshot.cancelled") == 1
    assert "screenshot.completed" not in recorder.types(request_id)
    # 重复取消返回 False，不重复发射事件。
    assert await runtime.cancel(request_id) is False
    assert recorder.types(request_id).count("screenshot.cancelled") == 1


async def test_task_timeout_sets_timeout_state() -> None:
    recorder = StreamRecorder()
    runtime = ScreenshotRuntime(
        recognizer=FakeRecognizer(gate=asyncio.Event()),
        answer_engine=make_engine(),
        publish=recorder.publish,
        task_timeout_seconds=0.05,
    )
    request_id = await runtime.analyze(make_image())
    status = await wait_terminal(runtime, request_id)
    assert status["state"] == "timeout"
    assert status["error"]["code"] == "timeout"
    failed = recorder.of(request_id, "screenshot.failed")
    assert len(failed) == 1
    assert failed[0].payload["code"] == "timeout"
    assert runtime.metrics()["counters"]["timeout"] == 1


async def test_retryable_recognition_error_retries_within_limit() -> None:
    recorder = StreamRecorder()
    recognizer = FakeRecognizer(
        retryable_error=RecognitionError("vision_timeout", retryable=True),
        failures_before_success=1,
    )
    runtime = ScreenshotRuntime(
        recognizer=recognizer,
        answer_engine=make_engine(["ok"]),
        publish=recorder.publish,
        max_retries=1,
    )
    request_id = await runtime.analyze(make_image())
    status = await wait_terminal(runtime, request_id)
    assert status["state"] == "completed"
    assert recognizer.calls == 2
    recognizing = [
        event for event in recorder.of(request_id, "screenshot.state") if event.payload.get("state") == "recognizing"
    ]
    assert [event.payload.get("attempt") for event in recognizing] == [1, 2]


async def test_non_retryable_recognition_error_fails_immediately() -> None:
    recognizer = FakeRecognizer(error=RecognitionError("no_content", retryable=False))
    runtime = ScreenshotRuntime(recognizer=recognizer, answer_engine=make_engine(), max_retries=1)
    request_id = await runtime.analyze(make_image())
    status = await wait_terminal(runtime, request_id)
    assert status["state"] == "failed"
    assert status["error"]["code"] == "no_content"
    assert recognizer.calls == 1


async def test_retry_limit_stops_after_allowed_attempts() -> None:
    recognizer = FakeRecognizer(
        retryable_error=RecognitionError("vision_timeout", retryable=True),
        failures_before_success=99,
    )
    runtime = ScreenshotRuntime(recognizer=recognizer, answer_engine=make_engine(), max_retries=2)
    request_id = await runtime.analyze(make_image())
    status = await wait_terminal(runtime, request_id)
    assert status["state"] == "failed"
    assert status["error"]["code"] == "vision_timeout"
    assert recognizer.calls == 3


async def test_missing_answer_engine_marks_answer_runtime_unavailable() -> None:
    runtime = ScreenshotRuntime(recognizer=FakeRecognizer(), answer_engine=None)
    request_id = await runtime.analyze(make_image())
    status = await wait_terminal(runtime, request_id)
    assert status["state"] == "failed"
    assert status["error"]["code"] == "answer_runtime_unavailable"
    assert status["recognition"] is not None


async def test_unknown_exception_message_is_not_leaked() -> None:
    class BrokenRecognizer:
        async def recognize(self, images: list[ScreenshotImage], *, force_vision: bool = False) -> RecognitionResult:
            raise RuntimeError("secret internal prompt text")

    runtime = ScreenshotRuntime(recognizer=BrokenRecognizer(), answer_engine=make_engine())
    request_id = await runtime.analyze(make_image())
    status = await wait_terminal(runtime, request_id)
    assert status["state"] == "failed"
    assert "secret internal prompt text" not in status["error"]["message"]


async def test_follow_up_keeps_screenshot_context_and_updates_parent() -> None:
    seen: list[list[dict[str, str]]] = []
    runtime = ScreenshotRuntime(
        recognizer=FakeRecognizer(),
        answer_engine=make_engine(["主回答"], seen=seen),
    )
    parent = await runtime.analyze(make_image(), request_id="req_parent_00001")
    await wait_terminal(runtime, parent)
    assert runtime.status(parent)["answer"] == "主回答"

    engine = runtime._answer_engine
    assert engine is not None
    child = await runtime.follow_up(parent, "为什么这样写？", request_id="req_child_000001")
    status = await wait_terminal(runtime, child)
    assert status["state"] == "completed"
    assert status["mode"] == "follow_up"
    assert status["parentRequestId"] == parent

    # 子任务上下文包含主回答与追问文本。
    messages = seen[-1]
    joined = "\n".join(message["content"] for message in messages)
    assert "主回答" in joined
    assert "为什么这样写？" in joined

    # 第二轮追问能继承第一轮追问历史（同一截图上下文）。
    grandchild = await runtime.follow_up(child, "有没有更优解？", request_id="req_grand_00001")
    await wait_terminal(runtime, grandchild)
    joined_latest = "\n".join(message["content"] for message in seen[-1])
    assert "为什么这样写？" in joined_latest
    assert "有没有更优解？" in joined_latest

    # 参数缺失/状态不满足的错误路径。
    with pytest.raises(ScreenshotRuntimeError) as empty_info:
        await runtime.follow_up(parent, "  ")
    assert empty_info.value.code == "question_required"
    with pytest.raises(ScreenshotRuntimeError) as missing_info:
        await runtime.follow_up("req_missing_0001", "问题")
    assert missing_info.value.code == "screenshot_not_found"


async def test_follow_up_requires_completed_parent() -> None:
    gate = asyncio.Event()
    runtime = ScreenshotRuntime(recognizer=FakeRecognizer(gate=gate), answer_engine=make_engine())
    parent = await runtime.analyze(make_image(), request_id="req_running_0001")
    with pytest.raises(ScreenshotRuntimeError) as info:
        await runtime.follow_up(parent, "为什么？")
    assert info.value.code == "screenshot_not_ready"
    await runtime.cancel(parent)


async def test_regenerate_creates_new_request_from_same_recognition() -> None:
    recognizer = FakeRecognizer()
    runtime = ScreenshotRuntime(recognizer=recognizer, answer_engine=make_engine(["重生成"]))
    parent = await runtime.analyze(make_image(), request_id="req_regen_p00001")
    await wait_terminal(runtime, parent)
    child = await runtime.regenerate(parent, request_id="req_regen_c00001", style="concise")
    status = await wait_terminal(runtime, child)
    assert status["state"] == "completed"
    assert status["mode"] == "region"
    assert status["parentRequestId"] == parent
    assert status["detailStyle"] == "concise"
    assert recognizer.calls == 1


async def test_history_cleanup_and_clear_all() -> None:
    runtime = ScreenshotRuntime(recognizer=FakeRecognizer(), answer_engine=make_engine(["x"]), max_tasks=3)
    ids = []
    for index in range(5):
        rid = f"req_history_{index:05d}"
        ids.append(rid)
        await runtime.analyze(make_image(), request_id=rid)
        await wait_terminal(runtime, rid)
    assert len(runtime.history(limit=50)) <= 3
    assert runtime.metrics()["tasks"] <= 3

    assert runtime.clear_history() >= 0
    assert runtime.history() == []
    await runtime.clear_all()
    assert runtime.metrics()["tasks"] == 0
    assert runtime.metrics()["active"] == 0


async def test_latency_t0_to_t7_recorded_without_content() -> None:
    now = [1000]

    def clock() -> int:
        return now[0]

    tracker = ScreenshotLatencyTracker(wall_clock_ms=clock, environment="test")
    recognizer = FakeRecognizer()

    async def stream(messages: list[dict[str, str]], *, max_tokens: int, temperature: float) -> AsyncIterator[str]:
        now[0] += 25
        yield "首段"
        now[0] += 30
        yield "完整答案"

    runtime = ScreenshotRuntime(
        recognizer=recognizer,
        answer_engine=ProgrammingAnswerEngine(stream=stream),
        latency=tracker,
        wall_clock_ms=clock,
        answer_model="deepseek-chat",
    )
    request_id = await runtime.analyze(make_image(), triggered_at=900, captured_at=950)
    await wait_terminal(runtime, request_id)
    # 汇报 T6 显示时间。
    assert tracker.mark_client(request_id, received_at_ms=now[0], displayed_at_ms=now[0] + 5) is True

    sample = tracker.status(request_id)
    assert sample is not None
    assert sample["t0"] == 900
    assert sample["t1"] == 950
    for key in ("t2", "t3", "t4", "t5", "t6", "t7"):
        assert sample[key] is not None, key
    assert sample["ocrMs"] == 12.5
    assert sample["deepseekFirstTokenMs"] is not None
    assert sample["firstDisplayMs"] is not None
    assert sample["completeMs"] is not None
    assert sample["endToEndMs"] is not None
    assert sample["model"] == "deepseek-chat"
    serialized = repr(sample)
    assert "完整答案" not in serialized
    assert "target" not in serialized

    metrics = tracker.metrics()
    assert metrics["environment"] == "test"
    assert metrics["sampleCount"] == 1
    assert metrics["durations"]["ocrMs"]["count"] == 1
    assert metrics["durations"]["deepseekFirstTokenMs"]["count"] == 1
    assert metrics["byModel"]["deepseek-chat"]["count"] == 1


def test_latency_tracker_is_bounded() -> None:
    tracker = ScreenshotLatencyTracker(max_samples=3, environment="test")
    for index in range(5):
        rid = f"req_{index:08d}"
        tracker.mark_triggered(rid, at_ms=index, mode="region")
        if index < 2:
            tracker.mark_completed(rid, at_ms=index + 10)
    # 5 条中逐出最老终态；最多保留 3 条。
    assert tracker.metrics()["sampleCount"] == 3


# ------------------------------------------------------------------ 语音与截图双模式隔离


class VoiceProvider:
    def __init__(self, chunks: list[str], delay: float = 0.01) -> None:
        self.chunks = chunks
        self.delay = delay
        self.closed = False

    async def stream(self, *, question: Any, context: Any) -> AsyncIterator[str]:
        try:
            for chunk in self.chunks:
                await asyncio.sleep(self.delay)
                yield chunk
        finally:
            self.closed = True


class VoiceRecorder:
    def __init__(self) -> None:
        self.events: list[RuntimeEvent] = []
        self.terminal = asyncio.Event()

    async def publish(self, event: RuntimeEvent) -> None:
        self.events.append(event)
        if event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
            self.terminal.set()

    def types(self) -> list[str]:
        return [event.type for event in self.events]


def make_question(text: str = "什么是闭包？") -> Any:
    engine = QuestionEngine(generation=1)
    item, _ = engine.ingest_final(segment_id=f"seg_{text}", source="loopback", text=text)
    assert item is not None
    return item


async def wait_condition(predicate: Callable[[], bool], limit_seconds: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + limit_seconds
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not met in time")


async def test_dual_mode_concurrent_voice_and_screenshot_complete_independently() -> None:
    voice_recorder = VoiceRecorder()
    voice_runtime = AnswerRuntime(provider=VoiceProvider(["语音", "回答"], delay=0.02), publish=voice_recorder.publish)
    shot_recorder = StreamRecorder()
    shot_runtime = ScreenshotRuntime(
        recognizer=FakeRecognizer(),
        answer_engine=make_engine(["截图", "回答"], delay=0.02),
        publish=shot_recorder.publish,
    )

    voice_id = await voice_runtime.submit_question(make_question(), session_id="s_voice")
    shot_id = await shot_runtime.analyze(make_image(), request_id="req_dual_000001")
    await asyncio.wait_for(voice_recorder.terminal.wait(), timeout=2)
    shot_status = await wait_terminal(shot_runtime, shot_id)

    assert voice_runtime.status(voice_id)["state"] == "completed"
    assert shot_status["state"] == "completed"
    assert shot_status["answer"] == "截图回答"
    # 事件类型/上下文互不污染。
    assert all(event.type.startswith("answer.") for event in voice_recorder.events)
    assert all(event.type.startswith("screenshot.") for event in shot_recorder.events)
    assert voice_id not in shot_runtime._tasks
    assert shot_id not in voice_runtime._tasks


async def test_cancel_screenshot_does_not_affect_running_voice_answer() -> None:
    voice_recorder = VoiceRecorder()
    voice_runtime = AnswerRuntime(provider=VoiceProvider(["一", "二", "三", "四"], delay=0.03), publish=voice_recorder.publish)
    shot_gate = asyncio.Event()
    shot_recorder = StreamRecorder()
    shot_runtime = ScreenshotRuntime(
        recognizer=FakeRecognizer(gate=shot_gate),
        answer_engine=make_engine(["截图回答"], delay=0.01),
        publish=shot_recorder.publish,
    )

    voice_id = await voice_runtime.submit_question(make_question("什么是语音问题？"), session_id="s_voice")
    shot_id = await shot_runtime.analyze(make_image(), request_id="req_cross_00001")
    await wait_condition(lambda: voice_runtime.status(voice_id)["state"] == "running")

    assert await shot_runtime.cancel(shot_id, reason="user_cancelled") is True
    shot_status = await wait_terminal(shot_runtime, shot_id)
    assert shot_status["state"] == "cancelled"

    await asyncio.wait_for(voice_recorder.terminal.wait(), timeout=2)
    assert voice_runtime.status(voice_id)["state"] == "completed"
    assert "answer.cancelled" not in voice_recorder.types()
    assert "answer.completed" in voice_recorder.types()
    assert shot_recorder.of(shot_id, "screenshot.cancelled")
    assert not shot_recorder.of(shot_id, "screenshot.completed")


async def test_cancel_voice_does_not_affect_running_screenshot_answer() -> None:
    voice_recorder = VoiceRecorder()
    voice_runtime = AnswerRuntime(provider=VoiceProvider(["一", "二", "三"], delay=0.05), publish=voice_recorder.publish)
    shot_recorder = StreamRecorder()
    stream_gate = asyncio.Event()
    shot_runtime = ScreenshotRuntime(
        recognizer=FakeRecognizer(),
        answer_engine=make_engine(["截图", "完整回答"], gate=stream_gate, delay=0.01),
        publish=shot_recorder.publish,
    )

    voice_id = await voice_runtime.submit_question(make_question("什么是语音问题？"), session_id="s_voice")
    shot_id = await shot_runtime.analyze(make_image(), request_id="req_cross_00002")
    await wait_condition(lambda: shot_runtime.status(shot_id)["state"] == "answering")

    assert await voice_runtime.cancel(voice_id, reason="user_cancelled") is True
    await asyncio.wait_for(voice_recorder.terminal.wait(), timeout=2)
    assert voice_runtime.status(voice_id)["state"] == "cancelled"

    stream_gate.set()
    shot_status = await wait_terminal(shot_runtime, shot_id)
    assert shot_status["state"] == "completed"
    assert shot_status["answer"] == "截图完整回答"
    assert "screenshot.cancelled" not in shot_recorder.types(shot_id)
    assert "answer.cancelled" in voice_recorder.types()
    assert "answer.completed" not in voice_recorder.types()
