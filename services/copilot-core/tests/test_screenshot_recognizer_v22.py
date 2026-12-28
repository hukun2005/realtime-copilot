"""V2.2 截图识别编排测试：OCR/Vision 互补、降级、统一输出与隐私。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from copilot_core.screenshot import (
    CodeBlock,
    NotConfiguredVisionProvider,
    OcrError,
    OcrResult,
    ProblemRecognizer,
    RapidOcrProvider,
    RecognitionError,
    RecognitionResult,
    ScreenshotImage,
    VisionError,
    VisionNotConfigured,
    VisionParseError,
    VisionResponse,
    build_screenshot_recognizer,
    describe_screenshot_ai,
    detect_programming_language,
    normalize_language,
    parse_vision_payload,
    result_from_ocr,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"1" * 64


def image(image_id: str = "img") -> ScreenshotImage:
    return ScreenshotImage(image_id=image_id, mime_type="image/png", data=PNG_BYTES)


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
    def __init__(
        self,
        *,
        content: str = "",
        error: Exception | None = None,
        latency_ms: float = 12.5,
    ) -> None:
        self.content = content
        self.error = error
        self.latency_ms = latency_ms
        self.calls: list[dict[str, Any]] = []

    async def understand(self, *, images: Any, prompt: str) -> VisionResponse:
        self.calls.append({"images": list(images), "prompt": prompt})
        if self.error is not None:
            raise self.error
        return VisionResponse(
            content=self.content,
            provider="fake-vision",
            model="fake-model",
            latency_ms=self.latency_ms,
        )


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
        "questionText": "给定一个整数数组和一个目标值，返回和为目标值的两个数的下标。",
        "programmingLanguage": "Python",
        "requirements": ["找出两个数使其和为目标值", "返回下标"],
        "constraints": ["2 <= n <= 10^5", "每个输入只对应一个答案"],
        "inputFormat": "第一行 n 和 target，第二行 n 个整数",
        "outputFormat": "输出两个下标",
        "examples": ["输入：[2,7,11,15], 9 输出：[0,1]"],
        "codeBlocks": [
            {
                "language": "python",
                "code": "def two_sum(nums, target):\n    seen = {}\n    for i, n in enumerate(nums):\n        if target - n in seen:\n            return [seen[target - n], i]\n        seen[n] = i\n    return []",
            }
        ],
        "tables": [{"title": "示例表", "headers": ["输入", "输出"], "rows": [["[2,7]", "[0,1]"]]}],
        "diagrams": [{"kind": "flowchart", "description": "遍历数组并用哈希表记录已见元素"}],
        "confidence": 0.92,
        "recognitionWarnings": ["示例区域略有模糊，已按可见内容提取"],
    },
    ensure_ascii=False,
)


async def test_high_quality_structured_ocr_skips_vision_by_default() -> None:
    ocr = FakeOcr(
        result=OcrResult(
            text=STRUCTURED_PROBLEM,
            confidence=0.95,
            latency_ms=8.0,
        )
    )
    vision = FakeVision(content=VISION_JSON)
    recognizer = ProblemRecognizer(ocr=ocr, vision=vision)
    result = await recognizer.recognize([image()])
    assert vision.calls == []
    assert ocr.calls == 1
    assert result.source == "ocr"
    assert result.programming_language == "python"
    assert result.requirements == ["返回数组中两个数的下标"]
    assert result.constraints == ["2 <= n <= 10^5"]
    assert result.input_format is not None and "第一行整数 n" in result.input_format
    assert result.output_format == "输出两个下标"
    assert result.examples[0] == "2 7 11 15"
    assert result.examples[1].startswith("0 1")
    assert result.ocr_latency_ms == pytest.approx(8.0)
    assert result.vision_latency_ms is None
    assert result.confidence == pytest.approx(0.95)
    assert result.uncertain is True
    assert any("本地 OCR" in warning for warning in result.recognition_warnings)
    assert recognizer.describe() == {"ocrConfigured": True, "visionEnabled": True, "ocrQualityThreshold": 0.72}


async def test_force_vision_supplements_even_when_ocr_is_structured() -> None:
    ocr = FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.95, latency_ms=5.0))
    vision = FakeVision(content=VISION_JSON)
    recognizer = ProblemRecognizer(ocr=ocr, vision=vision)
    result = await recognizer.recognize([image()], force_vision=True)
    assert len(vision.calls) == 1
    assert "两数之和" in vision.calls[0]["prompt"]
    assert len(vision.calls[0]["images"]) == 1
    assert result.source == "ocr+vision"
    assert result.programming_language == "python"
    assert result.code_blocks and "two_sum" in result.code_blocks[0].code
    assert result.tables[0].headers == ["输入", "输出"]
    assert result.diagrams[0].kind == "flowchart"
    assert result.vision_latency_ms == pytest.approx(12.5)
    assert result.ocr_latency_ms == pytest.approx(5.0)


async def test_low_confidence_ocr_calls_vision_and_merges_structured_output() -> None:
    ocr = FakeOcr(
        result=OcrResult(
            text="给定数组 nums 和目标值 target 输出两个下标",
            confidence=0.41,
            needs_vision=True,
            warnings=["本地 OCR 置信度偏低，建议启用视觉模型或人工核对"],
            latency_ms=11.0,
        )
    )
    vision = FakeVision(content=VISION_JSON)
    result = await ProblemRecognizer(ocr=ocr, vision=vision).recognize([image()])
    assert len(vision.calls) == 1
    assert result.source == "ocr+vision"
    assert any("本地 OCR" in warning and "视觉模型" in warning for warning in result.recognition_warnings)
    assert any("示例区域略有模糊" in warning for warning in result.recognition_warnings)
    assert result.question_text.startswith("给定一个整数数组")
    assert result.confidence == pytest.approx(0.92)
    assert result.uncertain is True


async def test_ocr_failure_falls_back_to_vision_with_multiple_images() -> None:
    ocr = FakeOcr(error=OcrError("ocr_failed"))
    vision = FakeVision(content=f"```json\n{VISION_JSON}\n```")
    recognizer = ProblemRecognizer(ocr=ocr, vision=vision)
    images = [image("a"), image("b")]
    result = await recognizer.recognize(images)
    assert len(vision.calls) == 1
    assert [item.image_id for item in vision.calls[0]["images"]] == ["a", "b"]
    assert result.source == "vision"
    assert result.question_text.startswith("给定一个整数数组")
    assert result.programming_language == "python"
    assert result.confidence == pytest.approx(0.92)
    assert result.ocr_latency_ms is None
    assert result.vision_latency_ms == pytest.approx(12.5)


async def test_ocr_not_configured_can_use_vision() -> None:
    vision = FakeVision(content=VISION_JSON)
    result = await ProblemRecognizer(ocr=None, vision=vision).recognize([image()])
    assert result.source == "vision"
    assert len(vision.calls) == 1


async def test_ocr_disabled_and_vision_disabled_reports_ocr_not_configured() -> None:
    recognizer = ProblemRecognizer(ocr=None, vision=None, vision_enabled=False)
    with pytest.raises(RecognitionError) as raised:
        await recognizer.recognize([image()])
    assert raised.value.code == "ocr_not_configured"
    assert raised.value.retryable is False


async def test_ocr_failed_and_vision_timeout_returns_controlled_timeout() -> None:
    ocr = FakeOcr(error=OcrError("ocr_failed"))
    vision = FakeVision(error=VisionError("timeout", retryable=True))
    with pytest.raises(RecognitionError) as raised:
        await ProblemRecognizer(ocr=ocr, vision=vision).recognize([image()])
    assert raised.value.code == "timeout"
    assert raised.value.retryable is True
    assert "超时" in raised.value.message
    assert "本地 OCR" in raised.value.message
    assert len(vision.calls) == 1


async def test_ocr_failed_and_vision_not_configured_returns_explicit_error() -> None:
    ocr = FakeOcr(error=OcrError("ocr_failed"))
    vision = FakeVision(error=VisionNotConfigured("missing_api_key"))
    with pytest.raises(RecognitionError) as raised:
        await ProblemRecognizer(ocr=ocr, vision=vision).recognize([image()])
    assert raised.value.code == "vision_not_configured"
    assert "视觉模型未配置" in raised.value.message
    assert "本地 OCR" in raised.value.message
    assert "missing_api_key" not in raised.value.message


async def test_ocr_result_degrades_safely_when_vision_times_out() -> None:
    ocr = FakeOcr(
        result=OcrResult(
            text=STRUCTURED_PROBLEM,
            confidence=0.9,
            needs_vision=True,
            latency_ms=7.0,
        )
    )
    vision = FakeVision(error=VisionError("timeout", retryable=True))
    result = await ProblemRecognizer(ocr=ocr, vision=vision).recognize([image()])
    assert result.source == "ocr"
    assert result.programming_language == "python"
    assert result.confidence <= 0.69
    assert result.uncertain is True
    assert any("视觉识别超时" in warning and "降级" in warning for warning in result.recognition_warnings)
    assert result.ocr_latency_ms == pytest.approx(7.0)
    assert result.vision_latency_ms is None


async def test_ocr_result_degrades_safely_when_vision_not_configured() -> None:
    ocr = FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.5, needs_vision=True))
    vision = NotConfiguredVisionProvider("missing_api_key")
    recognizer = ProblemRecognizer(ocr=ocr, vision=vision, vision_enabled=True)
    result = await recognizer.recognize([image()])
    assert result.source == "ocr"
    assert result.uncertain is True
    assert any("视觉模型不可用" in warning for warning in result.recognition_warnings)


async def test_ocr_result_degrades_safely_when_vision_fails_or_returns_invalid_json() -> None:
    ocr = FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.4, needs_vision=True))
    failed = FakeVision(error=VisionError("upstream_unavailable", retryable=True))
    failed_result = await ProblemRecognizer(ocr=ocr, vision=failed).recognize([image()])
    assert failed_result.source == "ocr"
    assert any("upstream_unavailable" in warning and "降级" in warning for warning in failed_result.recognition_warnings)

    invalid = FakeVision(content="这不是 JSON")
    invalid_result = await ProblemRecognizer(ocr=ocr, vision=invalid).recognize([image()])
    assert invalid_result.source == "ocr"
    assert any("invalid_response" in warning for warning in invalid_result.recognition_warnings)


async def test_ocr_failed_and_invalid_vision_response_raises() -> None:
    ocr = FakeOcr(error=OcrError("ocr_failed"))
    with pytest.raises(RecognitionError) as invalid:
        await ProblemRecognizer(ocr=ocr, vision=FakeVision(content="not json")).recognize([image()])
    assert invalid.value.code == "invalid_response"

    with pytest.raises(RecognitionError) as empty:
        await ProblemRecognizer(ocr=ocr, vision=FakeVision(content="{}")).recognize([image()])
    assert empty.value.code == "no_content"


async def test_empty_ocr_text_requires_vision_or_no_content() -> None:
    empty_ocr = FakeOcr(result=OcrResult(text="   ", confidence=0.0))
    with pytest.raises(RecognitionError) as raised:
        await ProblemRecognizer(ocr=empty_ocr, vision=None, vision_enabled=False).recognize([image()])
    assert raised.value.code == "no_content"

    vision = FakeVision(content=VISION_JSON)
    result = await ProblemRecognizer(ocr=empty_ocr, vision=vision).recognize([image()])
    assert result.source == "vision"
    assert len(vision.calls) == 1


async def test_vision_empty_json_object_and_empty_question_warnings() -> None:
    ocr = FakeOcr(error=OcrError("ocr_failed"))
    minimal = json.dumps(
        {"requirements": ["实现两数之和"], "programmingLanguage": "Go", "confidence": 0.9}
    )
    result = await ProblemRecognizer(ocr=ocr, vision=FakeVision(content=minimal)).recognize([image()])
    assert result.source == "vision"
    assert result.question_text == ""
    assert result.requirements == ["实现两数之和"]
    assert result.constraints == []
    assert result.programming_language == "go"
    assert any("未能识别出题目文本" in warning for warning in result.recognition_warnings)
    assert result.uncertain is True


async def test_recognizer_validates_images_before_providers() -> None:
    ocr = FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.9))
    vision = FakeVision(content=VISION_JSON)
    recognizer = ProblemRecognizer(ocr=ocr, vision=vision)
    with pytest.raises(RecognitionError) as no_images:
        await recognizer.recognize([])
    assert no_images.value.code == "no_images"
    bad = ScreenshotImage(image_id="bad", mime_type="image/png", data=b"")
    with pytest.raises(RecognitionError) as empty_image:
        await recognizer.recognize([bad])
    assert empty_image.value.code == "empty_image"
    assert ocr.calls == 0
    assert vision.calls == []


def test_parse_vision_payload_handles_fences_warnings_and_types() -> None:
    payload = {
        "questionText": "题目",
        "programmingLanguage": "C++",
        "requirements": ["要求1", "", 2],
        "constraints": "约束1",
        "inputFormat": 123,
        "outputFormat": None,
        "examples": "示例",
        "codeBlocks": [
            {"language": "c++", "code": "int main(){}"},
            {"language": "python", "code": "   "},
            "invalid",
        ],
        "tables": [{"headers": "bad", "rows": [["a"], "bad"]}],
        "diagrams": ["流程图：A -> B", {"kind": "er", "description": "用户与订单"}],
        "confidence": "0.4",
        "recognitionWarnings": ["条件模糊", "条件模糊", ""],
    }
    result = parse_vision_payload("说明文字\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```")
    assert result.source == "vision"
    assert result.question_text == "题目"
    assert result.programming_language == "cpp"
    assert result.requirements == ["要求1", "2"]
    assert result.constraints == ["约束1"]
    assert result.input_format == "123"
    assert result.output_format is None
    assert result.examples == ["示例"]
    assert len(result.code_blocks) == 1
    assert result.code_blocks[0] == CodeBlock(language="cpp", code="int main(){}")
    assert result.tables[0].headers == []
    assert result.tables[0].rows == [["a"]]
    assert result.diagrams[0].description == "流程图：A -> B"
    assert result.diagrams[1].kind == "er"
    assert result.confidence == pytest.approx(0.4)
    assert "条件模糊" in result.recognition_warnings
    assert any("置信度较低" in warning for warning in result.recognition_warnings)
    assert result.uncertain is True

    snake = parse_vision_payload(
        json.dumps(
            {
                "question_text": "snake",
                "programming_language": "TypeScript",
                "code_blocks": [{"language": "ts", "code": "const a: number = 1"}],
                "confidence": 0.8,
            }
        )
    )
    assert snake.question_text == "snake"
    assert snake.programming_language == "typescript"
    assert snake.code_blocks[0].language == "typescript"

    missing_confidence = parse_vision_payload('{"questionText": "题目"}')
    assert missing_confidence.confidence == pytest.approx(0.5)
    assert any("置信度" in warning for warning in missing_confidence.recognition_warnings)

    with pytest.raises(VisionParseError):
        parse_vision_payload("")
    with pytest.raises(VisionParseError):
        parse_vision_payload("not json")
    with pytest.raises(VisionParseError):
        parse_vision_payload("{bad json}")
    with pytest.raises(VisionParseError):
        parse_vision_payload("[1, 2]")


def test_ocr_fenced_and_loose_code_extraction_and_language_detection() -> None:
    fenced = result_from_ocr(
        OcrResult(
            text="用 JavaScript 实现：\n```js\nfunction sum(a, b) {\n  return a + b;\n}\n```",
            confidence=0.9,
        )
    )
    assert fenced.programming_language == "javascript"
    assert len(fenced.code_blocks) == 1
    assert fenced.code_blocks[0].language == "javascript"
    assert "function sum" in fenced.code_blocks[0].code

    loose = result_from_ocr(
        OcrResult(
            text="请用 Go 编写程序\npackage main\nfunc main() {\n\tfmt.Println(1)\n}",
            confidence=0.9,
        )
    )
    assert loose.programming_language == "go"
    assert loose.code_blocks
    assert "package main" in loose.code_blocks[0].code
    assert any("代码块" in warning for warning in loose.recognition_warnings) is False

    missing_code = result_from_ocr(OcrResult(text="请用 Java 实现两数之和", confidence=0.9))
    assert missing_code.programming_language == "java"
    assert missing_code.code_blocks == []
    assert any("未提取到完整代码块" in warning for warning in missing_code.recognition_warnings)

    no_structure = result_from_ocr(OcrResult(text="这是一道关于数组的普通问题描述，没有明确格式。", confidence=0.9))
    assert no_structure.programming_language is None
    assert no_structure.requirements == []
    assert any("未能完整解析题目结构" in warning for warning in no_structure.recognition_warnings)

    low = result_from_ocr(OcrResult(text="内容", confidence=0.3))
    assert low.uncertain is True
    assert any("置信度较低" in warning for warning in low.recognition_warnings)
    assert "当前仅使用本地 OCR" in low.recognition_warnings[0]


def test_language_normalization_and_detection() -> None:
    assert normalize_language("C++") == "cpp"
    assert normalize_language("c#") == "csharp"
    assert normalize_language("py") == "python"
    assert normalize_language("unknown") is None
    assert detect_programming_language("请使用 C++ 实现") == "cpp"
    assert detect_programming_language("请用 JavaScript 编写函数") == "javascript"
    assert detect_programming_language("def solve(x):\n    return x") == "python"
    assert detect_programming_language("SELECT id FROM users WHERE active = 1") == "sql"
    assert detect_programming_language("public class Main { public static void main(String[] args) {} }") == "java"
    assert detect_programming_language("普通文本没有代码") is None


def test_result_to_dict_has_required_camel_case_fields() -> None:
    result = RecognitionResult(
        question_text="题目",
        programming_language="python",
        requirements=["a"],
        constraints=["b"],
        input_format="in",
        output_format="out",
        examples=["ex"],
        code_blocks=[CodeBlock(language="python", code="pass")],
        confidence=0.95,
        source="ocr",
        ocr_latency_ms=3.0,
    )
    payload = result.to_dict()
    expected_keys = {
        "questionText",
        "programmingLanguage",
        "requirements",
        "constraints",
        "inputFormat",
        "outputFormat",
        "examples",
        "codeBlocks",
        "tables",
        "diagrams",
        "confidence",
        "recognitionWarnings",
        "source",
        "uncertain",
        "timings",
    }
    assert expected_keys.issubset(payload.keys())
    assert payload["questionText"] == "题目"
    assert payload["programmingLanguage"] == "python"
    assert payload["codeBlocks"][0]["code"] == "pass"
    assert payload["timings"] == {"ocrMs": 3.0, "visionMs": None}
    json.dumps(payload)


async def test_factory_wires_env_and_replaces_providers() -> None:
    env = {
        "RTC_VISION_ENABLED": "1",
        "RTC_VISION_API_KEY": "sk-secret-key",
        "RTC_VISION_BASE_URL": "https://vision.example.test/v1",
        "RTC_VISION_MODEL": "vision-model",
    }
    described = describe_screenshot_ai(env)
    assert described["ocrProvider"] == "rapidocr"
    assert described["ocrLocalOnly"] is True
    assert described["localOnly"] is False
    assert described["vision"]["apiKeyConfigured"] is True
    assert "sk-secret-key" not in json.dumps(described, ensure_ascii=False)

    disabled = build_screenshot_recognizer(env={}, ocr_provider=RapidOcrProvider(engine=lambda data: ([], 0.0)))
    assert disabled.describe()["visionEnabled"] is False

    ocr = FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.9))
    replaced = build_screenshot_recognizer(env={}, ocr_provider=ocr, vision_provider=FakeVision(content=VISION_JSON))
    assert replaced.describe()["visionEnabled"] is True
    result = await replaced.recognize([image()], force_vision=True)
    assert result.source == "ocr+vision"

    missing_key_env = {
        "RTC_VISION_ENABLED": "1",
        "RTC_VISION_BASE_URL": "https://vision.example.test/v1",
    }
    missing = build_screenshot_recognizer(env=missing_key_env, ocr_provider=FakeOcr(error=OcrError("ocr_failed")))
    with pytest.raises(RecognitionError) as raised:
        await missing.recognize([image()])
    assert raised.value.code == "vision_not_configured"
    assert "sk-secret-key" not in str(raised.value)

    fallback = build_screenshot_recognizer(
        env=missing_key_env,
        ocr_provider=FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.4, needs_vision=True)),
    )
    degraded = await fallback.recognize([image()])
    assert degraded.source == "ocr"
    assert any("视觉模型不可用" in warning for warning in degraded.recognition_warnings)


async def test_vision_provider_without_key_from_factory_degrades() -> None:
    ocr = FakeOcr(result=OcrResult(text=STRUCTURED_PROBLEM, confidence=0.9))
    recognizer = build_screenshot_recognizer(
        env={"RTC_VISION_ENABLED": "1", "RTC_VISION_API_KEY": "sk-x"},
        ocr_provider=ocr,
    )
    # 无 base_url → 占位 Provider；高质量 OCR 不触发远程调用，仍返回本地结果。
    assert recognizer.describe()["visionEnabled"] is True
    result = await recognizer.recognize([image()])
    assert result.source == "ocr"
