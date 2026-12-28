"""V2.2 本地 OCR Provider 单元测试（使用注入引擎，不依赖真实 OCR 模型）。"""

from __future__ import annotations

from typing import Any

import pytest
from copilot_core.screenshot import OcrError, OcrNotConfigured, RapidOcrProvider, ScreenshotImage


def image() -> ScreenshotImage:
    return ScreenshotImage(image_id="img", mime_type="image/png", data=b"\x89PNG\r\n\x1a\n0123456789")


class FakeEngine:
    def __init__(self, output: Any) -> None:
        self.output = output
        self.calls = 0

    def __call__(self, data: bytes) -> Any:
        self.calls += 1
        assert data.startswith(b"\x89PNG")
        return self.output


async def test_rapidocr_parses_standard_tuple_output() -> None:
    engine = FakeEngine(
        (
            [
                [[[0, 0], [10, 0], [10, 5], [0, 5]], "题目：两数之和，请用 Python 实现", 0.95],
                [[[0, 10], [10, 10], [10, 15], [0, 15]], "输入格式：两个整数", 0.9],
            ],
            0.02,
        )
    )
    provider = RapidOcrProvider(engine=engine)
    result = await provider.recognize([image()])
    assert result.text == "题目：两数之和，请用 Python 实现\n输入格式：两个整数"
    assert result.confidence == pytest.approx(0.925)
    assert result.provider == "rapidocr"
    assert result.needs_vision is False
    assert result.warnings == []
    assert result.latency_ms >= 0
    assert engine.calls == 1


async def test_rapidocr_parses_dict_and_object_outputs() -> None:
    dict_engine = FakeEngine({"txts": ["SELECT id FROM users", "WHERE active = 1"], "scores": [0.9, 0.8]})
    dict_result = await RapidOcrProvider(engine=dict_engine, min_text_length=1).recognize([image()])
    assert dict_result.text == "SELECT id FROM users\nWHERE active = 1"
    assert dict_result.confidence == pytest.approx(0.85)

    class Output:
        txts = ("def solve(n):", "    return n * 2")
        scores = (0.91, 0.92)

    object_result = await RapidOcrProvider(engine=FakeEngine(Output())).recognize([image()])
    assert object_result.text == "def solve(n):\n    return n * 2"
    assert object_result.confidence == pytest.approx(0.915)


async def test_rapidocr_low_confidence_or_short_text_requests_vision() -> None:
    low_engine = FakeEngine([[[[0, 0]], "def foo():", 0.4], 0.01])
    low = await RapidOcrProvider(engine=low_engine).recognize([image()])
    assert low.needs_vision is True
    assert any("置信度偏低" in warning for warning in low.warnings)

    short = await RapidOcrProvider(engine=FakeEngine([[[[0, 0]], "x=1", 0.9], 0.01])).recognize([image()])
    assert short.confidence == pytest.approx(0.9)
    assert short.needs_vision is True


async def test_rapidocr_errors_are_safe_and_explicit() -> None:
    with pytest.raises(OcrError) as no_images:
        await RapidOcrProvider(engine=FakeEngine([])).recognize([])
    assert no_images.value.code == "no_images"

    with pytest.raises(OcrError) as no_content:
        await RapidOcrProvider(engine=FakeEngine(([], 0.01))).recognize([image()])
    assert no_content.value.code == "no_content"

    class BrokenEngine:
        def __call__(self, data: bytes) -> Any:
            raise RuntimeError("engine failed with raw image bytes:" + data.hex())

    with pytest.raises(OcrError) as failed:
        await RapidOcrProvider(engine=BrokenEngine()).recognize([image()])
    assert failed.value.code == "ocr_failed"
    assert "89504e47" not in str(failed.value)
    assert "raw image bytes" not in str(failed.value)

    with pytest.raises(OcrNotConfigured) as init_failed:
        await RapidOcrProvider(engine_factory=lambda: (_ for _ in ()).throw(ImportError("missing"))).recognize(
            [image()]
        )
    assert init_failed.value.code == "ocr_not_configured"
    assert init_failed.value.reason == "engine_init_failed"


async def test_rapidocr_joins_multiple_images() -> None:
    outputs = [
        ([[[[0, 0]], "第一张图片的问题描述", 0.95]], 0.02),
        ([[[[0, 0]], "第二张图片的补充说明", 0.9]], 0.02),
    ]

    class SequentialEngine:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, data: bytes) -> Any:
            self.calls += 1
            return outputs[self.calls - 1]

    engine = SequentialEngine()
    result = await RapidOcrProvider(engine=engine).recognize([image(), image()])
    assert result.text == "第一张图片的问题描述\n第二张图片的补充说明"
    assert engine.calls == 2
