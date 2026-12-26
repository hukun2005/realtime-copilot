"""V2.1 阶段一：AnswerRuntime 内存治理与并发竞态。"""

from __future__ import annotations

import asyncio

from copilot_core.answering import AnswerRuntime
from copilot_core.detection import QuestionEngine, QuestionState


class Recorder:
    def __init__(self) -> None:
        self.events = []
        self.done = asyncio.Event()
        self.delta = asyncio.Event()

    async def publish(self, event) -> None:
        self.events.append(event)
        if event.type == "answer.delta":
            self.delta.set()
        if event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
            self.done.set()


class FastProvider:
    def __init__(self, chunks: tuple[str, ...] = ("答案。",)) -> None:
        self.chunks = chunks
        self.calls = 0

    async def stream(self, *, question, context):
        self.calls += 1
        for chunk in self.chunks:
            yield chunk


class SlowProvider:
    def __init__(self, chunks: tuple[str, ...] = ("第一段。", "第二段。", "第三段。"), delay: float = 0.02) -> None:
        self.chunks = chunks
        self.delay = delay
        self.gates: dict[str, asyncio.Event] = {}

    async def stream(self, *, question, context):
        gate = self.gates.get(question.text)
        if gate is not None:
            await gate.wait()
        for chunk in self.chunks:
            await asyncio.sleep(self.delay)
            yield chunk


def question(engine: QuestionEngine, index: int, text: str | None = None):
    item, _ = engine.ingest_final(
        segment_id=f"gov_{index}",
        source="loopback",
        text=text or f"第 {index} 题：MySQL 索引为什么用 B+ 树？",
    )
    assert item is not None
    return item


async def _run_one(runtime: AnswerRuntime, recorder: Recorder, item, session_id: str = "sess_gov") -> str:
    recorder.done.clear()
    request_id = await runtime.submit_question(item, session_id=session_id, dedupe=False)
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    return request_id


async def test_stats_and_task_cache_are_bounded() -> None:
    """1000 次任务后：性能样本与任务缓存都有明确上限。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(
        provider=FastProvider(),
        publish=recorder.publish,
        cleanup_keep=50,
        stats_window=120,
    )
    for index in range(1000):
        await _run_one(runtime, recorder, question(engine, index))
    metrics = runtime.metrics()
    assert metrics["submitted"] == 1000
    assert metrics["completed"] == 1000
    assert metrics["firstTokenSamples"] == 120
    assert metrics["firstTokenCapacity"] == 120
    assert metrics["trackedTasks"] <= 51  # cleanup_keep + 当前提交
    assert metrics["trackedSessions"] == 1
    assert metrics["oldAnswerOverwrites"] == 0
    await runtime.close()


async def test_session_index_is_bounded_and_keeps_active_session() -> None:
    """会话索引按 max_sessions 回收最旧非活跃会话，正在运行的会话不会被淘汰。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(provider=FastProvider(), publish=recorder.publish, max_sessions=5)
    for index in range(20):
        await _run_one(runtime, recorder, question(engine, index), session_id=f"sess_{index:02d}")
    metrics = runtime.metrics()
    assert metrics["trackedSessions"] <= 5
    assert metrics["historySessions"] <= 5
    assert runtime.history("sess_19")
    assert runtime.history("sess_00") == []
    # 活动会话不淘汰：用阻塞 Provider 保持一个任务运行，再提交多个其他会话
    await runtime.close()

    recorder2 = Recorder()
    slow = SlowProvider(chunks=("完成。",), delay=0.0)
    active_item = question(engine, 900, "阻塞中的活动问题？")
    gate = asyncio.Event()
    slow.gates[active_item.text] = gate
    runtime2 = AnswerRuntime(provider=slow, publish=recorder2.publish, max_sessions=2)
    active = await runtime2.submit_question(active_item, session_id="sess_active", dedupe=False)
    for index in range(5):
        recorder2.done.clear()
        rid = await runtime2.submit_question(question(engine, 100 + index), session_id=f"sess_o_{index}", dedupe=False)
        await asyncio.wait_for(recorder2.done.wait(), timeout=2)
        assert runtime2.status(rid)["state"] == "completed"
    assert runtime2.status(active) is not None
    assert runtime2.status(active)["state"] == "running"
    gate.set()
    await asyncio.sleep(0.05)
    assert runtime2.status(active)["state"] == "completed"
    await runtime2.close()


async def test_release_session_cancels_and_frees_state() -> None:
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(provider=SlowProvider(delay=0.05), publish=recorder.publish)
    item = question(engine, 1)
    recorder.delta.clear()
    request_id = await runtime.submit_question(item, session_id="sess_rel", dedupe=False)
    await asyncio.wait_for(recorder.delta.wait(), timeout=2)

    cancelled = await runtime.release_session("sess_rel")
    assert cancelled == 1
    assert runtime.status(request_id)["state"] == "cancelled"
    assert runtime.history("sess_rel") == []
    assert item.state is QuestionState.CANCELLED
    metrics = runtime.metrics()
    assert metrics["trackedSessions"] == 0
    assert metrics["historySessions"] == 0
    await runtime.close()


async def test_twenty_rapid_questions_only_last_wins() -> None:
    """连续提交 20 个问题：只有最后一个完成，旧任务不得覆盖新答案。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(provider=SlowProvider(delay=0.005), publish=recorder.publish)
    items = [question(engine, index) for index in range(20)]
    request_ids = []
    for item in items:
        request_ids.append(await runtime.submit_question(item, session_id="sess_race", dedupe=False))
        await asyncio.sleep(0)

    last_id = request_ids[-1]
    deadline = asyncio.get_running_loop().time() + 3
    while runtime.status(last_id)["state"] != "completed":
        assert asyncio.get_running_loop().time() < deadline, "最后一个任务未完成"
        await asyncio.sleep(0.005)

    completed = [event for event in recorder.events if event.type == "answer.completed"]
    assert [event.request_id for event in completed] == [last_id]
    for old_id in request_ids[:-1]:
        assert runtime.status(old_id)["state"] == "cancelled"
        types = [event.type for event in recorder.events if event.request_id == old_id]
        assert types.count("answer.completed") == 0
        assert types[-1] == "answer.cancelled"
    assert runtime.metrics()["oldAnswerOverwrites"] == 0
    await runtime.close()


async def test_cancel_then_regenerate_and_late_old_chunks_are_ignored() -> None:
    """流式生成中取消 → 立即重新生成；旧任务迟到的 chunk 不得污染新答案。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    provider = SlowProvider(chunks=("旧答案片段", "旧答案片段2"), delay=0.03)
    runtime = AnswerRuntime(provider=provider, publish=recorder.publish)
    item = question(engine, 1)
    recorder.delta.clear()
    first_id = await runtime.submit_question(item, session_id="sess_regen", dedupe=False)
    await asyncio.wait_for(recorder.delta.wait(), timeout=2)

    assert await runtime.cancel(first_id) is True
    old_count_at_cancel = len([event for event in recorder.events if event.request_id == first_id])
    recorder.done.clear()
    provider.chunks = ("新答案。",)
    new_id = await runtime.regenerate(first_id, answer_style="concise")
    assert new_id is not None and new_id != first_id
    await asyncio.wait_for(recorder.done.wait(), timeout=2)

    assert runtime.status(new_id)["state"] == "completed"
    assert runtime.status(first_id)["state"] == "cancelled"
    old_events_after = [event for event in recorder.events if event.request_id == first_id][old_count_at_cancel:]
    assert old_events_after == []
    completed = [event for event in recorder.events if event.type == "answer.completed"]
    assert [event.request_id for event in completed] == [new_id]
    assert runtime.metrics()["oldAnswerOverwrites"] == 0
    await runtime.close()


async def test_multi_session_isolation() -> None:
    """多会话并发：会话 A 的新问题不会取消会话 B 的任务，答案互不串线。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    runtime = AnswerRuntime(provider=SlowProvider(delay=0.01), publish=recorder.publish)
    item_a = question(engine, 1, "第一个会话的问题？")
    item_b = question(engine, 2, "第二个会话的问题？")
    recorder.done.clear()
    id_a = await runtime.submit_question(item_a, session_id="sess_a", dedupe=False)
    id_b = await runtime.submit_question(item_b, session_id="sess_b", dedupe=False)
    assert id_a != id_b
    # 两个会话各只有一个活动任务，均不应互相取消
    for _ in range(200):
        states = (runtime.status(id_a)["state"], runtime.status(id_b)["state"])
        if states == ("completed", "completed"):
            break
        await asyncio.sleep(0.01)
    assert runtime.status(id_a)["state"] == "completed"
    assert runtime.status(id_b)["state"] == "completed"
    assert runtime.status(id_a)["sessionId"] == "sess_a"
    assert runtime.status(id_b)["sessionId"] == "sess_b"
    completed = {event.request_id for event in recorder.events if event.type == "answer.completed"}
    assert completed == {id_a, id_b}
    await runtime.close()


async def test_out_of_order_provider_cannot_overwrite_newer_answer() -> None:
    """旧任务阻塞后迟到返回（乱序）：不得发出任何旧 delta/completed。"""
    engine = QuestionEngine(generation=1)
    recorder = Recorder()
    provider = SlowProvider(chunks=("迟到旧答案。",), delay=0.01)
    old_item = question(engine, 1, "旧问题？")
    gate = asyncio.Event()
    provider.gates[old_item.text] = gate
    runtime = AnswerRuntime(provider=provider, publish=recorder.publish)

    old_id = await runtime.submit_question(old_item, session_id="sess_ooo", dedupe=False)
    await asyncio.sleep(0.02)  # 让旧任务卡在 gate 上
    new_item = question(engine, 2, "新问题？")
    recorder.done.clear()
    new_id = await runtime.submit_question(new_item, session_id="sess_ooo", dedupe=False)
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    gate.set()  # 释放旧任务
    await asyncio.sleep(0.05)

    assert runtime.status(old_id)["state"] == "cancelled"
    assert runtime.status(new_id)["state"] == "completed"
    completed = [event for event in recorder.events if event.type == "answer.completed"]
    assert [event.request_id for event in completed] == [new_id]
    assert runtime.metrics()["oldAnswerOverwrites"] == 0
    await runtime.close()


async def test_timeout_marks_task_failed_and_question_failed() -> None:
    engine = QuestionEngine(generation=1)
    recorder = Recorder()

    class NeverProvider:
        async def stream(self, *, question, context):
            await asyncio.sleep(10)
            yield "never"

    runtime = AnswerRuntime(provider=NeverProvider(), publish=recorder.publish, timeout_seconds=0.05)
    item = question(engine, 1)
    request_id = await runtime.submit_question(item, session_id="sess_timeout", dedupe=False)
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    assert runtime.status(request_id)["state"] == "failed"
    assert item.state is QuestionState.FAILED
    failed = [event for event in recorder.events if event.type == "answer.failed"]
    assert failed and failed[0].payload["code"] == "timeout"
    await runtime.close()
