"""V2.2 PR6：截图问答端到端场景 A–H（注入 Provider/Engine，不冒充真实模型）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from copilot_core.screenshot import (
    OcrError,
    OcrResult,
    ProblemRecognizer,
    ProgrammingAnswerEngine,
    ScreenshotImage,
    ScreenshotLatencyTracker,
    ScreenshotRuntime,
    VisionError,
    VisionResponse,
    parse_programming_answer,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"e2e" * 12
STRUCTURED_PROBLEM = """题目：两数之和
要求：返回数组中两个数的下标
输入格式：第一行整数 n，第二行 n 个整数
输出格式：输出两个下标
约束：2 <= n <= 10^5
示例：
输入：2 7 11 15
输出：0 1
请用 Python 实现。"""

VISION_JSON = json.dumps(
    {
        "questionText": "给定整数数组 nums 和目标值 target，返回和为 target 的两个元素下标。",
        "programmingLanguage": "Java",
        "requirements": ["返回两个下标"],
        "constraints": ["2 <= n <= 10^4"],
        "inputFormat": "第一行 n target，第二行 nums",
        "outputFormat": "两个下标",
        "examples": ["nums=[2,7,11,15], target=9 -> [0,1]"],
        "codeBlocks": [],
        "tables": [],
        "diagrams": [{"kind": "flowchart", "description": "遍历并记录值到下标的映射"}],
        "confidence": 0.91,
        "recognitionWarnings": [],
    },
    ensure_ascii=False,
)

SIX_SECTION_ANSWER = """## 1. 题目理解
要求返回两个下标，约束 2 <= n <= 10^5。

## 2. 解题思路
使用哈希表记录已遍历元素的值和下标。

## 3. 完整代码
```python
def two_sum(nums, target):
    seen = {}
    for i, num in enumerate(nums):
        if target - num in seen:
            return [seen[target - num], i]
        seen[num] = i
    return []
```

## 4. 复杂度分析
时间复杂度 O(n)，空间复杂度 O(n)。

## 5. 测试用例
- 正常：[2,7,11,15], target=9 -> [0,1]
- 空输入：[]
- 单元素：[1], target=1 -> []
- 极端：n=10^5
- 重复元素：[3,3], target=6 -> [0,1]
- 边界：target=0
- 异常输入：长度小于 2 返回 []

## 6. 代码解释
seen 保存值到下标映射，一次遍历完成。
"""


class FakeOcr:
    def __init__(self, *, result: OcrResult | None = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls = 0

    async def recognize(self, images: Any) -> OcrResult:
        self.calls += 1
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


class FakeVision:
    def __init__(self, *, content: str = VISION_JSON, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.calls = 0

    async def understand(self, *, images: Any, prompt: str) -> VisionResponse:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return VisionResponse(content=self.content, provider="fake-vision", model="fake-vision-model", latency_ms=15.0)


class FakeAnswerEngine:
    """基于真实 ProgrammingAnswerEngine 的提示词构造，仅注入可控的文本流。"""

    def __init__(self, *, answer: str = SIX_SECTION_ANSWER, delay: float = 0.0, big_chunk: bool = False) -> None:
        self.answer = answer
        self.delay = delay
        self.big_chunk = big_chunk
        self.messages_seen: list[list[dict[str, str]]] = []

        async def stream(
            messages: list[dict[str, str]],
            *,
            max_tokens: int,
            temperature: float,
        ) -> AsyncIterator[str]:
            self.messages_seen.append(messages)
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.big_chunk:
                yield self.answer
                return
            step = 80
            for index in range(0, len(self.answer), step):
                yield self.answer[index : index + step]

        self._inner = ProgrammingAnswerEngine(stream=stream)

    def create_context(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.create_context(*args, **kwargs)

    def stream_answer(self, recognition: Any, *, language_preference: str | None = None, style: str = "detailed") -> AsyncIterator[str]:
        return self._inner.stream_answer(recognition, language_preference=language_preference, style=style)


def make_runtime(
    recognizer: Any,
    engine: Any,
    *,
    recorder: list[Any] | None = None,
    latency: ScreenshotLatencyTracker | None = None,
    **kwargs: Any,
) -> ScreenshotRuntime:
    async def publish(event: Any) -> None:
        if recorder is not None:
            recorder.append(event)

    return ScreenshotRuntime(
        recognizer=recognizer,
        answer_engine=engine,
        publish=publish,
        latency=latency,
        **kwargs,
    )


def image() -> list[ScreenshotImage]:
    return [ScreenshotImage(image_id="img_e2e", mime_type="image/png", data=PNG_BYTES)]


async def test_scenario_a_capture_ocr_answer_with_t0_t7() -> None:
    clock = [1000]

    def now() -> int:
        return clock[0]

    latency = ScreenshotLatencyTracker(wall_clock_ms=now, environment="test-injected")
    recognizer = ProblemRecognizer(
        ocr=FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.96, latency_ms=9.0)),
        vision=FakeVision(),
        vision_enabled=False,
    )
    engine = FakeAnswerEngine()
    recorder: list[Any] = []
    runtime = make_runtime(recognizer, engine, recorder=recorder, latency=latency, wall_clock_ms=now)

    clock[0] = 1010
    request_id = await runtime.analyze(image(), request_id="req_e2e_a000001", triggered_at=1000, captured_at=1005)
    status = await runtime.wait(request_id, wait_seconds=2.0)
    assert status is not None and status["state"] == "completed"
    assert status["recognition"]["source"] == "ocr"
    assert status["recognition"]["programmingLanguage"] == "python"
    # 六段式回答完整落盘。
    parsed = parse_programming_answer(status["answer"])
    assert len(parsed.sections) == 6
    assert len(parsed.code_blocks) == 1
    assert "two_sum" in parsed.code_blocks[0].code
    # 提示词中包含 OCR 结果与目标语言，且 OCR 结构化结果已注入。
    prompt_text = "\n".join(message["content"] for message in engine.messages_seen[0])
    assert "两数之和" in prompt_text
    assert "Python" in prompt_text

    clock[0] += 120
    assert latency.mark_client(request_id, received_at_ms=clock[0], displayed_at_ms=clock[0] + 8) is True
    sample = latency.status(request_id)
    assert sample is not None
    for key in ("t0", "t1", "t2", "t3", "t4", "t5", "t6", "t7"):
        assert sample[key] is not None, key
    assert sample["ocrMs"] == 9.0
    metrics = latency.metrics()
    assert metrics["environment"] == "test-injected"
    assert metrics["durations"]["deepseekFirstTokenMs"]["count"] == 1
    assert metrics["durations"]["firstDisplayMs"]["count"] == 1
    assert metrics["durations"]["completeMs"]["count"] == 1
    assert "两数之和" not in repr(metrics)
    assert any(event.type == "screenshot.completed" for event in recorder)


async def test_scenario_b_ocr_failure_falls_back_to_vision() -> None:
    vision = FakeVision()
    recognizer = ProblemRecognizer(
        ocr=FakeOcr(error=OcrError("ocr_failed")),
        vision=vision,
        vision_enabled=True,
    )
    runtime = make_runtime(recognizer, FakeAnswerEngine())
    request_id = await runtime.analyze(image(), request_id="req_e2e_b000001")
    status = await runtime.wait(request_id, wait_seconds=2.0)
    assert status is not None and status["state"] == "completed"
    assert status["recognition"]["source"] == "vision"
    assert status["recognition"]["programmingLanguage"] == "java"
    assert status["recognition"]["diagrams"][0]["kind"] == "flowchart"
    assert vision.calls == 1
    assert "Java" in "\n".join(m["content"] for m in runtime._answer_engine.messages_seen[0])


async def test_scenario_c_vision_timeout_degrades_to_uncertain_ocr_result() -> None:
    recognizer = ProblemRecognizer(
        ocr=FakeOcr(result=OcrResult(text="题目：判断回文串\n要求：返回是否为回文", confidence=0.55, latency_ms=6.0)),
        vision=FakeVision(error=VisionError("vision_timeout", retryable=True)),
        vision_enabled=True,
    )
    engine = FakeAnswerEngine(answer="## 1. 题目理解\n回文串判断。")
    runtime = make_runtime(recognizer, engine)
    request_id = await runtime.analyze(image(), request_id="req_e2e_c000001")
    status = await runtime.wait(request_id, wait_seconds=2.0)
    assert status is not None and status["state"] == "completed"
    recognition = status["recognition"]
    assert recognition["source"] in ("ocr", "ocr+vision")
    assert recognition["uncertain"] is True
    assert recognition["confidence"] < 0.7
    assert recognition["recognitionWarnings"]
    # 未编造约束：OCR 没看到约束字段，识别结果不应凭空生成约束。
    assert recognition["constraints"] == []
    assert recognition["questionText"].startswith("题目：判断回文串")


async def test_scenario_d_rapid_consecutive_screenshots_do_not_overwrite() -> None:
    recognizer = ProblemRecognizer(
        ocr=FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.95, latency_ms=5.0)),
        vision=None,
        vision_enabled=False,
    )
    runtime = make_runtime(recognizer, FakeAnswerEngine(delay=0.005), max_concurrent=3)
    # 前 3 个任务占用并发槽位，后续快速截图应明确返回 busy，不覆盖旧任务。
    ids: list[str] = []
    for index in range(5):
        rid = f"req_rapid_{index:05d}"
        if index < 3:
            ids.append(await runtime.analyze(image(), request_id=rid))
        else:
            try:
                await runtime.analyze(image(), request_id=rid)
                raise AssertionError("expected screenshot_busy")
            except Exception as info:
                assert getattr(info, "code", None) == "screenshot_busy"
    for rid in ids:
        status = await runtime.wait(rid, wait_seconds=2.0)
        assert status is not None and status["state"] == "completed"
        assert status["answer"] == SIX_SECTION_ANSWER
    history_ids = {item["requestId"] for item in runtime.history(limit=50)}
    assert set(ids) <= history_ids


async def test_scenario_g_long_code_output_is_split_into_bounded_deltas() -> None:
    big_answer = "## 3. 完整代码\n```python\n" + "\n".join(f"x_{i} = {i}" for i in range(1200)) + "\n```\n"
    recognizer = ProblemRecognizer(
        ocr=FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.95)),
        vision=None,
        vision_enabled=False,
    )
    recorder: list[Any] = []
    runtime = make_runtime(
        recognizer,
        FakeAnswerEngine(answer=big_answer, big_chunk=True),
        recorder=recorder,
    )
    request_id = await runtime.analyze(image(), request_id="req_e2e_g000001")
    status = await runtime.wait(request_id, wait_seconds=3.0)
    assert status is not None and status["state"] == "completed"
    deltas = [event for event in recorder if event.type == "screenshot.delta"]
    assert len(deltas) > 1
    assert all(len(event.payload["delta"]) <= 4000 for event in deltas)
    assert [event.payload["sequence"] for event in deltas] == list(range(1, len(deltas) + 1))
    assert "".join(event.payload["delta"] for event in deltas) == big_answer
    completed = [event for event in recorder if event.type == "screenshot.completed"][-1]
    assert completed.payload["answer"] == big_answer


async def test_scenario_h_accelerated_soak_resources_stay_bounded() -> None:
    """加速长稳：150 轮任务后验证任务表、延迟样本有界且无残留活动任务（非 30 分钟真实计时）。"""
    recognizer = ProblemRecognizer(
        ocr=FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.95)),
        vision=None,
        vision_enabled=False,
    )
    latency = ScreenshotLatencyTracker(max_samples=20, environment="soak-injected")
    runtime = make_runtime(
        recognizer,
        FakeAnswerEngine(answer="## 1. 题目理解\nok"),
        latency=latency,
        max_tasks=10,
        max_concurrent=2,
    )
    baseline_tasks = asyncio.all_tasks()
    for index in range(150):
        rid = f"req_soak_{index:06d}"
        await runtime.analyze(image(), request_id=rid)
        status = await runtime.wait(rid, wait_seconds=2.0)
        assert status is not None and status["state"] == "completed"
        assert runtime.active_count() == 0
    assert len(runtime.history(limit=100)) <= 10
    assert runtime.metrics()["tasks"] <= 10
    assert latency.metrics()["sampleCount"] <= 20
    leftover = [task for task in asyncio.all_tasks() if task not in baseline_tasks and not task.done()]
    assert leftover == []
    await runtime.close()
