"""V2.1 阶段四：实时语音链路（延迟分解 / 自适应 VAD 句尾 / 过期片段 / Partial 预览 / 重复问题去重）。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from copilot_core.answering import AnswerRuntime
from copilot_core.asr import AsrManager, AsrResult, Segmenter, SpeechSegment, VadEventKind, VadFrame
from copilot_core.asr.vad import SOURCES
from copilot_core.detection import Question, QuestionEngine, QuestionState, QuestionTopic, QuestionType
from copilot_core.tickets import TicketIssuer


def _frame(index: int, *, speech: bool) -> VadFrame:
    peak = -20.0 if speech else -90.0
    return VadFrame(
        source="loopback",
        sequence=index,
        capture_ts_ns=index * 20_000_000,
        pcm16=b"\x01\x00" * 320,
        sample_rate=16000,
        channels=1,
        frame_duration_ms=20,
        peak_dbfs=peak,
        rms_dbfs=peak,
    )


def test_adaptive_end_silence_delays_cutoff_on_long_speech() -> None:
    # 默认行为不变：400ms 静音即结束
    default = Segmenter(threshold_dbfs=-50.0, start_ms=120, end_silence_ms=400, pre_roll_ms=0)
    ended_at_default: int | None = None
    for index in range(520):
        default.push(_frame(index, speech=True))
    for offset in range(30):
        events = default.push(_frame(520 + offset, speech=False))
        if any(event.kind is VadEventKind.SPEECH_ENDED for event in events):
            ended_at_default = offset + 1
            break
    assert ended_at_default == 20  # 20 * 20ms = 400ms

    # 自适应：10s+ 连续说话后，句尾静音阈值延长到 520ms，避免过早截断
    adaptive = Segmenter(
        threshold_dbfs=-50.0,
        start_ms=120,
        end_silence_ms=400,
        pre_roll_ms=0,
        adaptive_end_silence=True,
        adaptive_threshold_ms=8000,
        adaptive_step_ms=120,
        adaptive_max_extra_ms=360,
    )
    for index in range(520):
        adaptive.push(_frame(index, speech=True))
    ended_at_adaptive: int | None = None
    for offset in range(40):
        events = adaptive.push(_frame(520 + offset, speech=False))
        if any(event.kind is VadEventKind.SPEECH_ENDED for event in events):
            ended_at_adaptive = offset + 1
            break
    assert ended_at_adaptive == 26  # 26 * 20ms = 520ms


def test_segment_has_created_at_timestamp() -> None:
    segment = SpeechSegment(
        segment_id="seg_x",
        source="loopback",
        start_ts_ns=0,
        end_ts_ns=1,
        frames=1,
        pcm16=b"",
        sample_rate=16000,
        channels=1,
        peak_dbfs=-20.0,
        rms_dbfs=-20.0,
    )
    assert isinstance(segment.created_at, float)
    assert abs(time.monotonic() - segment.created_at) < 5


def _segment(segment_id: str, *, created_at: float | None = None) -> SpeechSegment:
    kwargs: dict[str, Any] = {}
    if created_at is not None:
        kwargs["created_at"] = created_at
    return SpeechSegment(
        segment_id=segment_id,
        source="loopback",
        start_ts_ns=1_000_000_000,
        end_ts_ns=2_000_000_000,
        frames=50,
        pcm16=b"\x00" * 640,
        sample_rate=16000,
        channels=1,
        peak_dbfs=-12.0,
        rms_dbfs=-20.0,
        **kwargs,
    )


class FakePipeline:
    def __init__(self) -> None:
        self.queues: dict[str, asyncio.Queue[SpeechSegment]] = {source: asyncio.Queue() for source in SOURCES}

    async def get_segment(self, source: str) -> SpeechSegment:
        return await self.queues[source].get()

    def push(self, item: SpeechSegment) -> None:
        self.queues[item.source].put_nowait(item)

    def release_segment(self, item: SpeechSegment) -> None:
        return None


class Collector:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def __call__(self, event: Any) -> None:
        self.events.append(event)

    def of(self, event_type: str) -> list[Any]:
        return [event for event in self.events if event.type == event_type]


class FixedProvider:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    async def connect(self, ticket: str) -> None:
        return None

    async def transcribe(self, item: SpeechSegment):
        self.calls += 1
        yield AsrResult(
            segment_id=item.segment_id,
            source=item.source,
            revision=0,
            text=self.text,
            start_ts_ns=item.start_ts_ns,
            end_ts_ns=item.end_ts_ns,
            final=True,
            confidence=0.9,
        )

    async def close(self) -> None:
        return None

    async def cancel(self) -> None:
        return None


async def _wait_for(predicate, *, seconds: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


async def test_manager_skips_expired_segment_and_reports_latency_breakdown() -> None:
    pipeline = FakePipeline()
    collector = Collector()
    provider = FixedProvider("什么是闭包？")
    tickets = TicketIssuer()
    tickets.begin_session()
    manager = AsrManager(
        pipeline=pipeline,
        tickets=tickets,
        provider=provider,
        generation=1,
        broadcast=collector,
        max_segment_age_seconds=5.0,
    )
    assert await manager.start() is True
    try:
        # 过期片段（20s 前产生）：直接丢弃，不调用 Provider
        pipeline.push(_segment("seg_old", created_at=time.monotonic() - 20.0))
        await _wait_for(lambda: manager.snapshot()["expiredSegments"] == 1)
        assert provider.calls == 0
        assert collector.of("asr.final") == []

        pipeline.push(_segment("seg_fresh"))
        await _wait_for(lambda: len(collector.of("asr.final")) == 1)
        assert provider.calls == 1
        snapshot = manager.snapshot()
        assert snapshot["queueSamples"] >= 2
        breakdown = snapshot["latencyBreakdown"]
        assert set(breakdown) == {"queueP50Ms", "queueP95Ms", "asrP50Ms", "asrP95Ms"}
        assert breakdown["queueP50Ms"] >= 0
        assert snapshot["latencySamples"] == 1
    finally:
        await manager.stop()


def test_partial_preview_does_not_store_or_trigger() -> None:
    engine = QuestionEngine(generation=1)
    hint = engine.preview("你在项目里负责")
    assert hint["likelyQuestion"] is True
    assert float(hint["confidence"]) > 0
    assert engine.metrics()["questions"] == 0
    assert engine.transcripts.recent(limit=10) == []

    quiet = engine.preview("嗯")
    assert quiet["likelyQuestion"] is False
    technical = engine.preview("什么是闭包？")
    assert technical["likelyQuestion"] is True
    assert technical["questionType"] == "technical"
    assert engine.preview("")["likelyQuestion"] is False

    # preview 之后 final 流程仍正常落库
    question, _ = engine.ingest_final(segment_id="seg_after_preview", source="loopback", text="什么是闭包？")
    assert question is not None
    assert engine.metrics()["questions"] == 1


def _question(text: str, qid: str) -> Question:
    return Question(
        id=qid,
        text=text,
        normalized_text=text,
        question_type=QuestionType.TECHNICAL,
        confidence=0.9,
        source="loopback",
        segment_id="seg_dup",
        state=QuestionState.CONFIRMED,
        topic=QuestionTopic.TECHNICAL_KNOWLEDGE.value,
        topic_confidence=0.9,
    )


class FastProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, *, question, context):
        self.calls += 1
        yield "答案。"


async def test_runtime_dedupes_duplicate_question_text_within_window() -> None:
    recorder = Collector()
    done = asyncio.Event()

    async def publish(event: Any) -> None:
        recorder.events.append(event)
        if event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
            done.set()

    provider = FastProvider()
    runtime = AnswerRuntime(provider=provider, publish=publish, dedupe_window_seconds=8.0)
    try:
        first_id = await runtime.submit_question(
            _question("什么是闭包？", "q_dup_001"), session_id="sess_dup_0001", dedupe=True
        )
        second_id = await runtime.submit_question(
            _question("什么是闭包？", "q_dup_002"), session_id="sess_dup_0001", dedupe=True
        )
        assert second_id == first_id
        await asyncio.wait_for(done.wait(), timeout=2)
        assert provider.calls == 1
        assert runtime.metrics()["submitted"] == 1
    finally:
        await runtime.close()

    # 关闭去重窗口后，相同文本重新提交会创建新任务
    provider2 = FastProvider()
    runtime2 = AnswerRuntime(provider=provider2, publish=publish, dedupe_window_seconds=0.0)
    try:
        a = await runtime2.submit_question(
            _question("什么是闭包？", "q_dup_101"), session_id="sess_dup_0002", dedupe=True
        )
        await asyncio.wait_for(done.wait(), timeout=2)
        b = await runtime2.submit_question(
            _question("什么是闭包？", "q_dup_102"), session_id="sess_dup_0002", dedupe=True
        )
        assert a != b
        assert runtime2.metrics()["submitted"] == 2
    finally:
        await runtime2.close()
