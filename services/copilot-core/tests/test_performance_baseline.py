"""V2 阶段七：回答链路性能基线（本地 FakeProvider）。

说明：
- 这里衡量的是 Core 内部开销（问题识别 → 首个 delta 事件、取消任务、抢占竞态、任务回收）。
- 真实 DeepSeek 网络首 Token 延迟需要真实 API Key 与网络环境，属于 BLOCKED，见 docs/PERFORMANCE.md。
"""

from __future__ import annotations

import asyncio
import time

from copilot_core.answering import AnswerRuntime
from copilot_core.detection import QuestionEngine, QuestionState


class Recorder:
    def __init__(self) -> None:
        self.events = []
        self.done = asyncio.Event()

    async def publish(self, event) -> None:
        self.events.append(event)
        if event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
            self.done.set()


class TimedProvider:
    def __init__(self, chunks: tuple[str, ...] = ("首句。", "第二句。", "第三句。"), delay: float = 0.0) -> None:
        self.chunks = chunks
        self.delay = delay

    async def stream(self, *, question, context):
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield chunk


def _question(engine: QuestionEngine, index: int):
    question, _ = engine.ingest_final(
        segment_id=f"perf_{index}",
        source="loopback",
        text=f"第 {index} 题：MySQL 索引为什么用 B+ 树？",
    )
    assert question is not None
    return question


async def _wait_first_delta(recorder: Recorder, request_id: str, limit: float = 2.0) -> float:
    started = time.perf_counter()
    deadline = started + limit
    while not any(event.type == "answer.delta" and event.request_id == request_id for event in recorder.events):
        if time.perf_counter() > deadline:
            raise AssertionError("未在预期时间内收到首个 delta")
        await asyncio.sleep(0.001)
    return (time.perf_counter() - started) * 1000


async def test_first_token_latency_baseline() -> None:
    """首 Token P50 ≤ 1000ms、P95 ≤ 2000ms（本地 FakeProvider 基线）。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(provider=TimedProvider(delay=0.002), publish=recorder.publish)
    for index in range(15):
        recorder.done.clear()
        question = _question(engine, index)
        request_id = await runtime.submit_question(question, session_id="perf", dedupe=False)
        await asyncio.wait_for(recorder.done.wait(), timeout=2)
        assert runtime.status(request_id)["state"] == "completed"

    metrics = runtime.metrics()
    assert metrics["firstTokenSamples"] == 15
    assert metrics["firstTokenP50Ms"] <= 1000
    assert metrics["firstTokenP95Ms"] <= 2000
    assert metrics["oldAnswerOverwrites"] == 0
    await runtime.close()


async def test_cancel_latency_baseline() -> None:
    """取消任务响应 ≤ 200ms。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(
        provider=TimedProvider(chunks=tuple("片段" for _ in range(50)), delay=0.05),
        publish=recorder.publish,
    )
    question = _question(engine, 1)
    request_id = await runtime.submit_question(question, session_id="perf", dedupe=False)
    await _wait_first_delta(recorder, request_id)

    started = time.perf_counter()
    await runtime.cancel(request_id)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert elapsed_ms <= 200
    assert runtime.status(request_id)["state"] == "cancelled"
    assert runtime.metrics()["cancelP95Ms"] <= 200
    assert question.state is QuestionState.CANCELLED
    await runtime.close()


async def test_rapid_supersede_never_overwrites_new_answer() -> None:
    """连续快速提问时：旧任务不得覆盖当前有效任务的答案。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(
        provider=TimedProvider(chunks=("第一段。", "第二段。", "第三段。", "第四段。"), delay=0.005),
        publish=recorder.publish,
    )
    questions = [_question(engine, index) for index in range(10)]
    request_ids: list[str] = []
    for question in questions:
        recorder.done.clear()
        request_ids.append(await runtime.submit_question(question, session_id="perf", dedupe=False))
        await asyncio.sleep(0)

    last_id = request_ids[-1]
    deadline = time.perf_counter() + 3
    while runtime.status(last_id)["state"] != "completed":
        if time.perf_counter() > deadline:
            raise AssertionError("最后一个任务未在预期时间内完成")
        await asyncio.sleep(0.005)

    completed = [event for event in recorder.events if event.type == "answer.completed"]
    assert [event.request_id for event in completed] == [last_id]
    for old_id in request_ids[:-1]:
        assert runtime.status(old_id)["state"] == "cancelled"

    # 旧任务在终态之后不得再发出任何 delta / completed
    for old_id in request_ids[:-1]:
        types = [event.type for event in recorder.events if event.request_id == old_id]
        assert types[-1] in ("answer.cancelled", "answer.failed")
        assert types.count("answer.completed") == 0

    assert runtime.metrics()["oldAnswerOverwrites"] == 0
    assert questions[-1].state is QuestionState.ANSWERED
    # 旧问题由 QuestionEngine 标为 superseded（或运行时标为 cancelled），都不得是 answered
    assert all(
        question.state in (QuestionState.CANCELLED, QuestionState.SUPERSEDED)
        for question in questions[:-1]
    )
    await runtime.close()


async def test_cleanup_bounds_tracked_tasks() -> None:
    """长时间运行：已结束任务可被回收，避免内存无限增长。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(provider=TimedProvider(chunks=("答案。",)), publish=recorder.publish)
    for index in range(30):
        recorder.done.clear()
        question = _question(engine, index)
        await runtime.submit_question(question, session_id="perf", dedupe=False)
        await asyncio.wait_for(recorder.done.wait(), timeout=2)

    assert runtime.metrics()["trackedTasks"] == 30
    removed = runtime.cleanup(keep=10)
    assert removed == 20
    assert runtime.metrics()["trackedTasks"] == 10
    await runtime.close()
