"""V2.1 阶段三：ASR 技术术语扩展、数字规范化、Partial/Final 稳定性与 Provider 对比评测。"""

from __future__ import annotations

import asyncio
from typing import Any

from copilot_core.asr import (
    AsrManager,
    AsrResult,
    Glossary,
    SpeechSegment,
    chinese_to_number,
    normalize_numbers,
)
from copilot_core.asr.vad import SOURCES
from copilot_core.evaluation import (
    compare_providers,
    evaluate_asr_provider,
    final_stability,
    numeric_accuracy,
)
from copilot_core.tickets import TicketIssuer

# ---------------------------------------------------------------------------
# 术语表
# ---------------------------------------------------------------------------


def test_glossary_covers_interview_terms() -> None:
    glossary = Glossary.default()
    cases = {
        "我们用拍森和加瓦": ("Python", "Java"),
        "前端用 type script 和 java script": ("TypeScript", "JavaScript"),
        "后端用 node js、springboot 和 fast api": ("Node.js", "Spring Boot", "FastAPI"),
        "部署用多克尔和 k8s，服务器是利纳克斯": ("Docker", "Kubernetes", "Linux"),
        "缓存用瑞迪斯，数据库是 my sql、postgres 和 mongo db": (
            "Redis",
            "MySQL",
            "PostgreSQL",
            "MongoDB",
        ),
        "通信基于 web socket 和 h t t p、t c p": ("WebSocket", "HTTP", "TCP"),
        "桌面端用 electron js，前端还有 react js 和 vue 3": ("Electron", "React", "Vue3"),
        "知识库用 r a g，模型用 deep seek，状态管理用皮尼亚": ("RAG", "DeepSeek", "Pinia"),
        "框架是维尤": ("Vue",),
    }
    for text, expected in cases.items():
        result = glossary.normalize(text, confidence=0.9)
        for term in expected:
            assert term in result.text, (text, term, result.text)
    # 同音别名仍受置信度门槛约束
    low = glossary.normalize("我们用拍森和加瓦", confidence=0.5)
    assert low.changed is False and low.text == "我们用拍森和加瓦"


# ---------------------------------------------------------------------------
# 数字规范化
# ---------------------------------------------------------------------------


def test_chinese_to_number_basic() -> None:
    assert chinese_to_number("九十五") == 95
    assert chinese_to_number("一百零五") == 105
    assert chinese_to_number("两千零二十五") == 2025
    assert chinese_to_number("三点五") == 3.5
    assert chinese_to_number("十二") == 12
    assert chinese_to_number("三十") == 30
    assert chinese_to_number("随便") is None


def test_normalize_numbers_cases() -> None:
    cases = {
        "百分之九十五": "95%",
        "百分之百": "100%",
        "百分之三点五": "3.5%",
        "百分之零点五": "0.5%",
        "准确率百分之八十到百分之九十": "准确率80%到90%",
        "延迟三到五个毫秒": "延迟3-5个毫秒",
        "性能提升三点五倍": "性能提升3.5倍",
        "下午三点半开会": "下午3:30开会",
        "三点十五分开始": "3:15开始",
        "上午十点整": "上午10:00",
        "下午三点": "下午3点",
        "二〇二五年十二月二十六日": "2025年12月26日",
        "Python 三点十二": "Python 3.12",
        "版本三点十二": "版本3.12",
        "三个月的项目": "3个月的项目",
        "一百多行代码": "100多行代码",
        "大概三十左右": "大概30左右",
        "一共两个服务、三家门店": "一共2个服务、3家门店",
    }
    for raw, expected in cases.items():
        result = normalize_numbers(raw)
        assert result.text == expected, (raw, result.text)
        assert result.raw == raw
        assert result.changed is True
        assert result.changes


def test_normalize_numbers_preserves_versions_and_non_numeric_phrases() -> None:
    unchanged = [
        "Python 3.12 和 95% 保持不变",
        "千万不要这样，有一点慢，我一个人看一下",
        "Vue3.4 和 SQLite3 以及 Redis 7.2 都不要改版本号",
        "统一风格，唯一选择，一般情况，十分好用",
    ]
    for text in unchanged:
        result = normalize_numbers(text)
        assert result.text == text, (text, result.text)
        assert result.changed is False


def test_glossary_integrates_number_normalization() -> None:
    glossary = Glossary.default()
    result = glossary.normalize("延迟降低了百分之三十，用瑞迪斯和拍森", confidence=0.9)
    assert result.raw == "延迟降低了百分之三十，用瑞迪斯和拍森"
    assert "30%" in result.text
    assert "Redis" in result.text and "Python" in result.text
    assert set(result.terms) == {"Redis", "Python"}
    assert result.number_changes
    assert any(item.replacement == "30%" for item in result.number_changes)


# ---------------------------------------------------------------------------
# 评测指标：数字准确率 / Final 稳定性 / Provider 对比
# ---------------------------------------------------------------------------


def test_numeric_accuracy_metric() -> None:
    score = numeric_accuracy("延迟降低30%，支持 Python 3.12", "延迟降低30%，支持 Python 3.1")
    assert score.total == 2
    assert score.correct == 1
    assert score.missing == ("3.12",)
    assert score.wrong == ("3.1",)
    assert score.accuracy == 0.5
    assert numeric_accuracy("没有数字", "也没有数字").accuracy == 1.0
    full = numeric_accuracy("支持 80%-90% 和 3.5 倍", "支持 80%-90% 和 3.5 倍")
    assert full.accuracy == 1.0 and full.total == 3


def test_final_stability_metric() -> None:
    clean = final_stability(
        [
            {"segmentId": "seg_1", "text": "第一个问题", "startTsNs": 0, "endTsNs": 100},
            {"segmentId": "seg_2", "text": "第二个问题", "startTsNs": 120, "endTsNs": 200},
        ]
    )
    assert clean.clean is True and clean.duplicates == 0

    messy = final_stability(
        [
            {"segmentId": "seg_1", "text": "第一个问题", "startTsNs": 0, "endTsNs": 100},
            {"segmentId": "seg_1", "text": "第一个问题", "startTsNs": 0, "endTsNs": 100},
            {"segmentId": "seg_1", "text": "第一个问题（改）", "startTsNs": 0, "endTsNs": 90},
            {"segmentId": "seg_2", "text": "第二个问题", "startTsNs": 50, "endTsNs": 160},
            {"segmentId": "seg_3", "text": "第三个问题", "startTsNs": 40, "endTsNs": 170},
        ]
    )
    assert messy.duplicates == 1
    assert messy.conflicts == 1
    assert messy.timestamp_regressions == 1
    assert messy.overlaps >= 1
    assert messy.out_of_order >= 1
    assert messy.clean is False


def test_compare_providers_synthetic() -> None:
    """Provider 对比框架（合成样本；真实 Provider 需要真实 Key，属于 BLOCKED）。"""
    results = {
        "provider_a": [
            {
                "id": "s1",
                "reference": "我们使用 Redis 和 Python 3.12，延迟降低30%",
                "hypothesis": "我们使用 Redis 和 Python 3.12，延迟降低30%",
                "terms": ["Redis", "Python"],
                "partials": ["我们使用", "我们使用 Redis", "我们使用 Redis 和 Python"],
                "finalLatencyMs": 120.0,
            }
        ],
        "provider_b": [
            {
                "id": "s1",
                "reference": "我们使用 Redis 和 Python 3.12，延迟降低30%",
                "hypothesis": "我们使用瑞迪斯和 Python 3.12，延迟降低30%",
                "terms": ["Redis", "Python"],
                "partials": ["我们", "我们使用", "我们使用瑞迪斯和 Python"],
                "finalLatencyMs": 260.0,
            }
        ],
    }
    report = compare_providers(results)
    assert set(report) == {"provider_a", "provider_b"}
    assert report["provider_a"]["cerMicro"] == 0.0
    assert report["provider_a"]["termAccuracy"] == 1.0
    assert report["provider_a"]["numericAccuracy"] == 1.0
    assert report["provider_a"]["finalLatencyP50Ms"] == 120.0
    assert report["provider_b"]["termAccuracy"] == 0.5
    assert report["provider_b"]["cerMicro"] > 0
    single = evaluate_asr_provider("solo", results["provider_a"])
    assert single.samples == 1 and 0.0 <= single.partial_stability <= 1.0


# ---------------------------------------------------------------------------
# AsrManager：重复 final 去重、partial 稳定性统计、数字修订记录
# ---------------------------------------------------------------------------


def _segment(segment_id: str, source: str = "loopback") -> SpeechSegment:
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


class ScriptedProvider:
    def __init__(self, script: list[tuple[int, str, bool, float]]) -> None:
        self.script = script

    async def connect(self, ticket: str) -> None:
        return None

    async def transcribe(self, item: SpeechSegment):
        for revision, text, final, confidence in self.script:
            yield AsrResult(
                segment_id=item.segment_id,
                source=item.source,
                revision=revision,
                text=text,
                start_ts_ns=item.start_ts_ns,
                end_ts_ns=item.end_ts_ns,
                final=final,
                confidence=confidence,
            )

    async def close(self) -> None:
        return None

    async def cancel(self) -> None:
        return None


async def test_manager_dedupes_final_and_tracks_stability_and_numbers() -> None:
    pipeline = FakePipeline()
    collector = Collector()
    script = [
        (0, "我们用拍森", False, 0.9),
        (1, "我们用拍森写", False, 0.9),
        (2, "我们用拍森，延迟降低了百分之三十", True, 0.9),
        (3, "我们用拍森，延迟降低了百分之三十", True, 0.9),  # 重复 final：应静默去重
        (4, "完全不同的文本", True, 0.9),  # 冲突 final：应报错
    ]
    provider = ScriptedProvider(script)
    tickets = TicketIssuer()
    tickets.begin_session()
    manager = AsrManager(
        pipeline=pipeline,
        tickets=tickets,
        provider=provider,
        generation=1,
        broadcast=collector,
        retry_backoff_seconds=0.0,
    )
    assert await manager.start() is True
    pipeline.push(_segment("seg_num_1"))

    deadline = asyncio.get_running_loop().time() + 3
    while not collector.of("asr.error"):
        assert asyncio.get_running_loop().time() < deadline, "等待 ASR 事件超时"
        await asyncio.sleep(0.01)
    await manager.stop()

    finals = collector.of("asr.final")
    assert len(finals) == 1
    text = str(finals[0].payload.text)
    assert "Python" in text and "30%" in text
    snapshot = manager.snapshot()
    assert snapshot["duplicateFinals"] == 1
    assert snapshot["glossary"]["numbers"] >= 1
    assert snapshot["glossary"]["terms"].get("Python", 0) == 1
    assert 0.0 <= snapshot["partialStability"] <= 1.0
    errors = collector.of("asr.error")
    code = getattr(errors[0].payload.code, "root", errors[0].payload.code)
    assert errors and code == "asr_segment_conflict"

    revisions = manager.revisions()
    assert revisions and revisions[0]["rawText"] == "我们用拍森，延迟降低了百分之三十"
    assert "30%" in revisions[0]["text"]
    assert revisions[0]["numberChanges"]
