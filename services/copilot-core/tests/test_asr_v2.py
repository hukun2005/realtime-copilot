"""V2 阶段三：ASR 术语表、上下文/置信度修订、重试、延迟统计与评测指标。"""

from __future__ import annotations

import asyncio
from typing import Any

from copilot_core.asr import (
    AsrError,
    AsrManager,
    AsrResult,
    Glossary,
    SpeechSegment,
)
from copilot_core.asr.vad import SOURCES
from copilot_core.evaluation import partial_stability, term_accuracy
from copilot_core.tickets import TicketIssuer

# ---------------------------------------------------------------------------
# Glossary
# ---------------------------------------------------------------------------


def test_glossary_normalizes_spacing_and_case() -> None:
    glossary = Glossary.default()
    result = glossary.normalize("我们用 type script 和 vue 3 开发，后端是 fast api 和 nodejs", confidence=0.9)
    assert result.changed is True
    assert "TypeScript" in result.text and "Vue3" in result.text
    assert "FastAPI" in result.text and "Node.js" in result.text
    assert result.raw.startswith("我们用 type script")
    assert set(result.terms) == {"TypeScript", "Vue3", "FastAPI", "Node.js"}


def test_glossary_confidence_and_context_gating() -> None:
    glossary = Glossary.default()
    # 同音别名需要高置信度
    high = glossary.normalize("我们用瑞迪斯做缓存", confidence=0.9)
    assert "Redis" in high.text
    low = glossary.normalize("我们用瑞迪斯做缓存", confidence=0.5)
    assert low.text == "我们用瑞迪斯做缓存" and low.changed is False
    # 歧义别名需要上下文 + 置信度
    with_context = glossary.normalize("前端视图三的响应式原理", confidence=0.8)
    assert "Vue3" in with_context.text
    without_context = glossary.normalize("视图三", confidence=0.9)
    assert without_context.text == "视图三"
    low_confidence = glossary.normalize("前端视图三的响应式原理", confidence=0.4)
    assert low_confidence.text == "前端视图三的响应式原理"


def test_glossary_preserves_versions_and_numbers() -> None:
    glossary = Glossary.default()
    text = "Vue3.4 和 SQLite3 以及 Redis 7.2 都不要改版本号"
    result = glossary.normalize(text, confidence=0.95)
    assert result.text == text
    assert result.changed is False


def test_glossary_spells_out_letter_acronyms() -> None:
    glossary = Glossary.default()
    result = glossary.normalize("通过 a p i 调用，底层用 t c p 和 h t t p s", confidence=0.9)
    assert "API" in result.text and "TCP" in result.text and "HTTPS" in result.text


# ---------------------------------------------------------------------------
# 评测指标
# ---------------------------------------------------------------------------


def test_term_accuracy_counts_missing_and_wrong_terms() -> None:
    terms = ["Vue3", "TypeScript", "Redis", "MySQL"]
    score = term_accuracy("Vue3 和 TypeScript 用 Redis", "Vue3 和 TypeScript 用 MySQL", terms)
    assert score.total == 3
    assert score.correct == 2
    assert score.missing == ("Redis",)
    assert score.wrong == ("MySQL",)
    assert score.accuracy == round(2 / 3, 4)
    assert term_accuracy("无术语", "无术语", terms).accuracy == 1.0


def test_partial_stability_metric() -> None:
    stable = partial_stability(["什么是", "什么是闭", "什么是闭包"])
    assert stable.revision_count == 3
    assert 0.0 <= stable.average_churn < 1.0
    assert stable.stability > 0.5
    jitter = partial_stability(["什么是闭包", "完全不相关的文本内容", "什么是闭包"])
    assert jitter.change_count == 2
    assert jitter.stability < stable.stability
    assert partial_stability(["只有一个"]).stability == 1.0
    assert partial_stability(["相同", "相同", "相同"]).change_count == 0


# ---------------------------------------------------------------------------
# AsrManager：术语修订 + 重试 + 延迟/修订记录
# ---------------------------------------------------------------------------


def segment(segment_id: str, source: str = "loopback") -> SpeechSegment:
    return SpeechSegment(
        segment_id=segment_id,
        source=source,
        start_ts_ns=1_000_000_000,
        end_ts_ns=2_000_000_000,
        frames=50,
        pcm16=b"\x00" * 640,
        sample_rate=16000,
        channels=1,
        peak_dbfs=-12.0,
        rms_dbfs=-20.0,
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


class FlakyProvider:
    def __init__(
        self,
        *,
        failures: int = 0,
        text: str = "我们用 type script 和 vue 3",
        confidence: float = 0.92,
        partial_before_failure: bool = False,
    ) -> None:
        self.failures = failures
        self.text = text
        self.confidence = confidence
        self.partial_before_failure = partial_before_failure
        self.calls = 0
        self.connected = False
        self.closed = False

    async def connect(self, ticket: str) -> None:
        self.connected = True

    async def transcribe(self, item: SpeechSegment):
        self.calls += 1
        if self.calls <= self.failures:
            if self.partial_before_failure:
                yield AsrResult(
                    segment_id=item.segment_id,
                    source=item.source,
                    revision=0,
                    text="我们",
                    start_ts_ns=item.start_ts_ns,
                    end_ts_ns=item.end_ts_ns,
                    final=False,
                    confidence=self.confidence,
                )
            raise AsrError("asr_timeout", "transient", retryable=True)
        yield AsrResult(
            segment_id=item.segment_id,
            source=item.source,
            revision=1,
            text=self.text,
            start_ts_ns=item.start_ts_ns,
            end_ts_ns=item.end_ts_ns,
            final=True,
            confidence=self.confidence,
        )

    async def close(self) -> None:
        self.closed = True

    async def cancel(self) -> None:
        return None


async def wait_for(predicate, *, seconds: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


def make_manager(provider: Any, *, max_retries: int = 2) -> tuple[AsrManager, FakePipeline, Collector]:
    tickets = TicketIssuer()
    tickets.begin_session()
    pipeline = FakePipeline()
    collector = Collector()
    manager = AsrManager(
        pipeline=pipeline,
        tickets=tickets,
        provider=provider,
        generation=1,
        broadcast=collector,
        max_retries=max_retries,
        retry_backoff_seconds=0.0,
    )
    return manager, pipeline, collector


async def test_manager_retries_retryable_error_then_applies_glossary() -> None:
    provider = FlakyProvider(failures=1)
    manager, pipeline, collector = make_manager(provider)
    await manager.start()
    try:
        pipeline.push(segment("seg_1"))
        await wait_for(lambda: len(collector.of("asr.final")) == 1)
        assert provider.calls == 2
        final = collector.of("asr.final")[0]
        assert final.payload.text == "我们用 TypeScript 和 Vue3"
        snapshot = manager.snapshot()
        assert snapshot["retries"] == 1
        assert snapshot["glossary"]["corrections"] == 1
        assert snapshot["glossary"]["terms"] == {"TypeScript": 1, "Vue3": 1}
        assert snapshot["latencySamples"] == 1 and snapshot["latencyP50Ms"] >= 0
        revisions = manager.revisions()
        assert len(revisions) == 1
        assert revisions[0]["rawText"] == "我们用 type script 和 vue 3"
        assert revisions[0]["text"] == "我们用 TypeScript 和 Vue3"
        assert revisions[0]["terms"] == ["TypeScript", "Vue3"]
        assert collector.of("asr.error") == []
    finally:
        await manager.stop()


async def test_manager_does_not_retry_after_partial_emitted() -> None:
    provider = FlakyProvider(failures=1, partial_before_failure=True)
    manager, pipeline, collector = make_manager(provider)
    await manager.start()
    try:
        pipeline.push(segment("seg_p"))
        await wait_for(lambda: len(collector.of("asr.error")) == 1)
        assert provider.calls == 1
        assert collector.of("asr.error")[0].payload.code.root == "asr_timeout"
        assert manager.snapshot()["retries"] == 0
    finally:
        await manager.stop()


async def test_manager_stops_after_retry_budget_exhausted() -> None:
    provider = FlakyProvider(failures=5)
    manager, pipeline, collector = make_manager(provider, max_retries=1)
    await manager.start()
    try:
        pipeline.push(segment("seg_x"))
        await wait_for(lambda: len(collector.of("asr.error")) == 1)
        assert provider.calls == 2
        assert manager.snapshot()["retries"] == 1
        assert collector.of("asr.error")[0].payload.code.root == "asr_timeout"
    finally:
        await manager.stop()


def test_asr_revisions_api_requires_token(client, token: str) -> None:
    assert client.get("/api/asr/revisions").status_code == 401
    response = client.get("/api/asr/revisions", headers={"X-Copilot-Token": token})
    assert response.status_code == 200
    assert response.json() == {"items": []}


async def test_manager_low_confidence_skips_homophone_correction() -> None:
    provider = FlakyProvider(failures=0, text="我们用瑞迪斯做缓存", confidence=0.4)
    manager, pipeline, collector = make_manager(provider)
    await manager.start()
    try:
        pipeline.push(segment("seg_low"))
        await wait_for(lambda: len(collector.of("asr.final")) == 1)
        assert collector.of("asr.final")[0].payload.text == "我们用瑞迪斯做缓存"
        assert manager.snapshot()["glossary"]["corrections"] == 0
        assert manager.revisions() == []
    finally:
        await manager.stop()
