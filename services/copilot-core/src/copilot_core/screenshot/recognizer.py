"""V2.2 统一图片理解入口：本地 OCR 优先 + 可配置 Vision 互补。

处理策略：
1. 本地 OCR 先提取文本；若 OCR 失败或结果不确定（低置信度、缺少题目结构），
   在用户显式启用视觉服务且 Provider 可用时调用 Vision 补充。
2. Vision 成功时与 OCR 结果合并；Vision 超时/失败/未配置时，若 OCR 有结果则
   降级为 OCR 并附加明确警告，否则返回稳定错误码。
3. 不确定的结果必须返回 ``recognitionWarnings`` 与 ``uncertain=True``，不编造
   图片中看不清的条件。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from .models import (
    CodeBlock,
    DiagramBlock,
    ImageValidationError,
    RecognitionError,
    RecognitionResult,
    ScreenshotImage,
    TableBlock,
    recognition_error_message,
    validate_screenshot_images,
)
from .ocr import OcrError, OcrNotConfigured, OcrProvider, OcrResult
from .vision import VisionError, VisionNotConfigured, VisionProvider

LANGUAGE_ALIASES: dict[str, str] = {
    "py": "python",
    "python3": "python",
    "python": "python",
    "java": "java",
    "c++": "cpp",
    "cpp": "cpp",
    "cxx": "cpp",
    "js": "javascript",
    "javascript": "javascript",
    "node": "javascript",
    "ts": "typescript",
    "typescript": "typescript",
    "go": "go",
    "golang": "go",
    "c#": "csharp",
    "csharp": "csharp",
    "cs": "csharp",
    "sql": "sql",
}

_EXPLICIT_LANGUAGE_RE = re.compile(
    r"(?:用|使用|语言|编写|实现|编程语言)\s*[:：]?\s*(python3?|java(?!script)|c\+\+|cpp|javascript|typescript|golang|go|c#|csharp|sql)"
    r"|(?:in|using|with)\s+(python3?|java(?!script)|c\+\+|cpp|javascript|typescript|golang|go|c#|csharp|sql)\b",
    re.IGNORECASE,
)

_LANGUAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("python", re.compile(r"(?m)(?:^\s*(?:def|class)\s+\w+|^\s*(?:from|import)\s+\w+|\bprint\s*\(|\bself\.)")),
    ("typescript", re.compile(r"(?m)(?::\s*(?:string|number|boolean|void)\b|\b(?:interface|type)\s+\w+\s*[={])")),
    ("java", re.compile(r"(?m)(?:\bpublic\s+(?:static\s+)?(?:class|void|int|String)\b|\bSystem\.out\.println\s*\()")),
    ("cpp", re.compile(r"(?m)(?:^\s*#include\s*[<\"]|\bstd::|\busing\s+namespace\s+std\b)")),
    ("csharp", re.compile(r"(?m)(?:^\s*using\s+System\s*;|\bConsole\.WriteLine\s*\(|\bnamespace\s+\w+\s*\{)")),
    ("go", re.compile(r"(?m)(?:^\s*package\s+main\b|^\s*func\s+\w+\s*\(|\bfmt\.(?:Print|Scan))")),
    ("javascript", re.compile(r"(?m)(?:\bfunction\s+\w+\s*\(|\bconsole\.log\s*\(|\b(?:const|let)\s+\w+\s*=|\b\w+\s*=>)")),
    ("sql", re.compile(r"(?im)(?:\bSELECT\b.+\bFROM\b|\bCREATE\s+TABLE\b|\bINSERT\s+INTO\b|\bUPDATE\b.+\bSET\b)")),
)

_FENCED_CODE_RE = re.compile(r"```([A-Za-z0-9+#_+-]*)[ \t]*\n?(.*?)```", re.DOTALL)

_SECTION_LABELS: dict[str, str] = {
    "题目要求": "requirements",
    "任务要求": "requirements",
    "要求": "requirements",
    "需求": "requirements",
    "请实现": "requirements",
    "请编写": "requirements",
    "请设计": "requirements",
    "约束": "constraints",
    "约束条件": "constraints",
    "限制": "constraints",
    "数据范围": "constraints",
    "复杂度要求": "constraints",
    "注意": "constraints",
    "提示": "constraints",
    "输入格式": "input_format",
    "输入描述": "input_format",
    "输出格式": "output_format",
    "输出描述": "output_format",
    "示例": "examples",
    "样例": "examples",
    "输入示例": "examples",
    "输出示例": "examples",
    "输入": "examples",
    "输出": "examples",
}

_LABEL_PATTERN = re.compile(
    r"^\s*(?P<label>" + "|".join(sorted(_SECTION_LABELS, key=len, reverse=True)) + r")\s*[:：]\s*(?P<rest>.*)$"
)

_CODE_LINE_RE = re.compile(
    r"(?:\bdef\b|\bclass\b|\bfunction\b|\breturn\b|#include|\bpublic\b|\bprivate\b|"
    r"\bpackage\s+\w+|\bfunc\s+\w+|\bfmt\.\w+|\b(?:println|printf|scanf)\s*\(|"
    r"\bselect\b.+\bfrom\b|\binsert\s+into\b|\bconsole\.log\b|\bSystem\.out\b|[{};]|=>|\b\w+\s*=[^=])",
    re.IGNORECASE,
)

_OCR_ONLY_WARNING = "当前仅使用本地 OCR，图表/图示/公式等结构可能未完整识别，请核对截图内容"
_LOW_CONFIDENCE_WARNING = "识别置信度较低，请仔细核对题目条件、约束与代码内容"


class VisionParseError(ValueError):
    """Vision 返回内容无法解析为结构化 JSON。"""


def normalize_language(value: str | None) -> str | None:
    if not value:
        return None
    key = value.strip().lower().lstrip(".")
    return LANGUAGE_ALIASES.get(key)


def detect_programming_language(text: str) -> str | None:
    """从题目描述或 OCR 文本中检测显式指定/代码特征语言。"""
    if not text:
        return None
    explicit = _EXPLICIT_LANGUAGE_RE.search(text)
    if explicit:
        raw = explicit.group(1) or explicit.group(2)
        normalized = normalize_language(raw)
        if normalized:
            return normalized
    for language, pattern in _LANGUAGE_PATTERNS:
        if pattern.search(text):
            return language
    return None


def build_vision_prompt(ocr_text: str | None = None) -> str:
    """构造要求严格 JSON 输出的视觉理解提示词；不包含密钥或系统信息。"""
    lines = [
        "你是严谨的图片题目识别器。请仔细理解用户提供的截图（多张图片属于同一道题目或同一任务）。",
        "只输出一个 JSON 对象，不要输出 Markdown 代码围栏或解释文字。JSON 字段必须为：",
        "{",
        '  "questionText": "完整题目/问题文本",',
        '  "programmingLanguage": "python|java|cpp|javascript|typescript|go|csharp|sql 或 null",',
        '  "requirements": ["明确要求的任务"],',
        '  "constraints": ["明确写出的约束条件，如数据范围/复杂度/限制"],',
        '  "inputFormat": "输入格式或 null",',
        '  "outputFormat": "输出格式或 null",',
        '  "examples": ["示例输入/输出/说明"],',
        '  "codeBlocks": [{"language": "语言或 null", "code": "代码文本"}],',
        '  "tables": [{"title": "标题或 null", "headers": ["列名"], "rows": [["单元格"]]}],',
        '  "diagrams": [{"kind": "flowchart|architecture|er|other", "description": "图的结构与关系"}],',
        '  "confidence": 0.0,',
        '  "recognitionWarnings": ["看不清或不确定的内容，必须明确写出"]',
        "}",
        "规则：",
        "1. 只提取图片中明确可见的内容；看不清、被遮挡或不确定的条件必须写入 recognitionWarnings，禁止编造。",
        "2. 代码截图需完整提取到 codeBlocks，保留缩进；表格与图示分别提取到 tables/diagrams。",
        "3. confidence 表示整体识别置信度（0 到 1）；有不确定内容时降低置信度并在 warnings 中说明。",
        "4. 题目指定语言时写入 programmingLanguage；未指定时可为 null。",
    ]
    if ocr_text and ocr_text.strip():
        lines.append("以下为本地 OCR 文本，可作参考；如与图片冲突，以图片可见内容为准：")
        lines.append(ocr_text.strip()[:6000])
    return "\n".join(lines)


def parse_vision_payload(content: str) -> RecognitionResult:
    """解析 Vision 返回的 JSON；结构不合法时抛出 :class:`VisionParseError`。"""
    if not isinstance(content, str) or not content.strip():
        raise VisionParseError("empty vision response")
    raw = content.strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", raw, re.DOTALL | re.IGNORECASE)
    if fenced:
        raw = fenced.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise VisionParseError("vision response is not a JSON object")
    candidate = raw[start : end + 1]
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise VisionParseError("vision response JSON is invalid") from exc
    if not isinstance(data, dict):
        raise VisionParseError("vision response must be a JSON object")

    warnings = _coerce_str_list(data.get("recognitionWarnings") or data.get("recognition_warnings"))
    confidence = _coerce_confidence(data.get("confidence"), warnings)
    code_blocks = _coerce_code_blocks(data.get("codeBlocks") or data.get("code_blocks"))
    result = RecognitionResult(
        question_text=_coerce_text(data.get("questionText") or data.get("question_text")) or "",
        programming_language=normalize_language(
            _coerce_text(data.get("programmingLanguage") or data.get("programming_language"))
        ),
        requirements=_coerce_str_list(data.get("requirements")),
        constraints=_coerce_str_list(data.get("constraints")),
        input_format=_coerce_text(data.get("inputFormat") or data.get("input_format")),
        output_format=_coerce_text(data.get("outputFormat") or data.get("output_format")),
        examples=_coerce_str_list(data.get("examples")),
        code_blocks=code_blocks,
        tables=_coerce_tables(data.get("tables")),
        diagrams=_coerce_diagrams(data.get("diagrams")),
        confidence=confidence,
        recognition_warnings=warnings,
        source="vision",
    )
    _apply_uncertainty_warnings(result)
    return result


def result_from_ocr(ocr_result: OcrResult) -> RecognitionResult:
    """把本地 OCR 文本保守地解析为结构化结果（仅提取明确标签/代码，不编造）。"""
    text = _clean_ocr_text(ocr_result.text)
    explicit_language = detect_programming_language(text)
    language = explicit_language
    warnings = list(ocr_result.warnings)
    warnings.append(_OCR_ONLY_WARNING)

    code_blocks = _extract_fenced_code_blocks(text)
    if not code_blocks:
        loose = _extract_loose_code_blocks(text, language)
        code_blocks.extend(loose)

    sections = _extract_labeled_sections(text)
    input_format = _join_section(sections.get("input_format"))
    output_format = _join_section(sections.get("output_format"))
    examples = [item for item in sections.get("examples", []) if item.strip()]
    requirements = [item for item in sections.get("requirements", []) if item.strip()]
    constraints = [item for item in sections.get("constraints", []) if item.strip()]

    confidence = max(0.0, min(1.0, float(ocr_result.confidence)))
    result = RecognitionResult(
        question_text=text,
        programming_language=language,
        requirements=requirements,
        constraints=constraints,
        input_format=input_format,
        output_format=output_format,
        examples=examples,
        code_blocks=code_blocks,
        confidence=confidence,
        recognition_warnings=warnings,
        source="ocr",
        ocr_latency_ms=ocr_result.latency_ms or None,
    )
    if not has_problem_structure(result):
        result.add_warning("未能完整解析题目结构（如输入/输出/约束），请检查识别结果")
    if language and not code_blocks:
        result.add_warning("未提取到完整代码块，请检查代码识别结果")
    if confidence < 0.6 or ocr_result.needs_vision:
        result.add_warning(_LOW_CONFIDENCE_WARNING)
    if not result.question_text:
        result.add_warning("未能识别出题目文本，请重新截图或检查图片内容")
    return result


def has_problem_structure(result: RecognitionResult) -> bool:
    """OCR 结果是否包含可用于编程题回答的结构化字段。"""
    return bool(
        result.code_blocks
        or result.requirements
        or result.constraints
        or result.input_format
        or result.output_format
        or result.examples
    )


class ProblemRecognizer:
    """OCR/Vision 统一识别器。"""

    def __init__(
        self,
        *,
        ocr: OcrProvider | None = None,
        vision: VisionProvider | None = None,
        vision_enabled: bool | None = None,
        ocr_quality_threshold: float = 0.72,
    ) -> None:
        self._ocr = ocr
        self._vision = vision
        self._vision_enabled = vision is not None if vision_enabled is None else vision_enabled
        self._ocr_quality_threshold = max(0.0, min(1.0, ocr_quality_threshold))

    async def recognize(
        self,
        images: Sequence[ScreenshotImage],
        *,
        force_vision: bool = False,
    ) -> RecognitionResult:
        try:
            validate_screenshot_images(list(images))
        except ImageValidationError as exc:
            raise RecognitionError(exc.code, exc.message) from exc

        ocr_result: OcrResult | None = None
        ocr_error: str | None = None
        if self._ocr is None:
            ocr_error = "ocr_not_configured"
        else:
            try:
                ocr_result = await self._ocr.recognize(images)
                if not ocr_result.text or not ocr_result.text.strip():
                    ocr_result = None
                    ocr_error = "no_content"
            except OcrNotConfigured as exc:
                ocr_error = exc.code
            except OcrError as exc:
                ocr_error = exc.code
            except Exception:
                ocr_error = "ocr_failed"

        ocr_preview = result_from_ocr(ocr_result) if ocr_result is not None else None
        needs_vision = ocr_result is None or ocr_preview is None or (
            force_vision
            or ocr_result.needs_vision
            or ocr_result.confidence < self._ocr_quality_threshold
            or not has_problem_structure(ocr_preview)
        )

        vision_result: RecognitionResult | None = None
        vision_error: VisionError | None = None
        vision_latency_ms: float | None = None
        if self._vision_enabled and self._vision is not None and needs_vision:
            try:
                response = await self._vision.understand(
                    images=images,
                    prompt=build_vision_prompt(ocr_result.text if ocr_result is not None else None),
                )
                vision_latency_ms = response.latency_ms
                vision_result = parse_vision_payload(response.content)
                if not vision_result.has_meaningful_content():
                    vision_error = VisionError("no_content")
                    vision_result = None
            except VisionError as exc:
                vision_error = exc
            except VisionParseError:
                vision_error = VisionError("invalid_response")
            except Exception:
                vision_error = VisionError("vision_failed")

        if vision_result is not None:
            result = self._merge_vision(ocr_result, ocr_preview, vision_result)
            result.ocr_latency_ms = ocr_result.latency_ms if ocr_result is not None else None
            result.vision_latency_ms = vision_latency_ms
            return result

        if ocr_result is not None and ocr_preview is not None:
            result = replace(ocr_preview)
            result.ocr_latency_ms = ocr_result.latency_ms or None
            if vision_error is not None:
                self._apply_vision_fallback(result, vision_error)
            if result.confidence < 0.6 or result.recognition_warnings:
                _apply_uncertainty_warnings(result)
            return result

        if vision_error is not None:
            raise RecognitionError(
                vision_error.code,
                self._failure_message(vision_error, ocr_error),
                retryable=vision_error.retryable,
                status=vision_error.status,
            )
        code = ocr_error or "no_content"
        raise RecognitionError(code, recognition_error_message(code))

    def _merge_vision(
        self,
        ocr_result: OcrResult | None,
        ocr_preview: RecognitionResult | None,
        vision_result: RecognitionResult,
    ) -> RecognitionResult:
        result = replace(vision_result)
        result.code_blocks = list(vision_result.code_blocks)
        result.tables = list(vision_result.tables)
        result.diagrams = list(vision_result.diagrams)
        result.recognition_warnings = list(vision_result.recognition_warnings)
        if ocr_result is not None and ocr_preview is not None:
            result.source = "ocr+vision"
            if not result.question_text.strip() and ocr_preview.question_text.strip():
                result.question_text = ocr_preview.question_text
            if not result.programming_language and ocr_preview.programming_language:
                result.programming_language = ocr_preview.programming_language
            if not result.requirements and ocr_preview.requirements:
                result.requirements = list(ocr_preview.requirements)
            if not result.constraints and ocr_preview.constraints:
                result.constraints = list(ocr_preview.constraints)
            if not result.input_format and ocr_preview.input_format:
                result.input_format = ocr_preview.input_format
            if not result.output_format and ocr_preview.output_format:
                result.output_format = ocr_preview.output_format
            if not result.examples and ocr_preview.examples:
                result.examples = list(ocr_preview.examples)
            if not result.code_blocks and ocr_preview.code_blocks:
                result.code_blocks = list(ocr_preview.code_blocks)
            for warning in ocr_preview.recognition_warnings:
                if warning == _OCR_ONLY_WARNING or "本地 OCR 置信度偏低" in warning:
                    continue
                result.add_warning(warning)
            if ocr_result.needs_vision or ocr_result.confidence < self._ocr_quality_threshold:
                result.add_warning("本地 OCR 置信度偏低，已由视觉模型补充识别，请核对结果")
        else:
            result.source = "vision"
        if not result.question_text.strip():
            result.add_warning("未能识别出题目文本，请检查截图或补充文字说明")
        if result.confidence < 0.6:
            result.add_warning(_LOW_CONFIDENCE_WARNING)
        return result

    def _apply_vision_fallback(self, result: RecognitionResult, error: VisionError) -> None:
        if isinstance(error, VisionNotConfigured):
            warning = "视觉模型不可用，已降级为本地 OCR 结果，请检查识别结果"
        elif error.code == "timeout":
            warning = "视觉识别超时，已降级为本地 OCR 结果，请检查识别结果"
        else:
            warning = f"视觉识别失败（{error.code}），已降级为本地 OCR 结果，请检查识别结果"
        result.add_warning(warning)
        if error.code == "timeout":
            result.confidence = min(result.confidence, 0.69)

    def _failure_message(self, error: VisionError, ocr_error: str | None) -> str:
        base = recognition_error_message(error.code)
        if isinstance(error, VisionNotConfigured):
            return f"{base}；本地 OCR 未能识别出内容（{ocr_error or 'no_content'}）"
        if error.code == "timeout":
            return f"{base}；本地 OCR 未能识别出内容，请重试"
        return f"{base}；本地 OCR 未能识别出内容"

    def describe(self) -> dict[str, Any]:
        return {
            "ocrConfigured": self._ocr is not None,
            "visionEnabled": self._vision_enabled and self._vision is not None,
            "ocrQualityThreshold": self._ocr_quality_threshold,
        }


def _apply_uncertainty_warnings(result: RecognitionResult) -> None:
    if result.confidence < 0.6:
        result.add_warning(_LOW_CONFIDENCE_WARNING)
    if not result.question_text.strip() and result.has_meaningful_content():
        result.add_warning("未能识别出题目文本，请检查识别结果")


def _clean_ocr_text(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    cleaned: list[str] = []
    blank = False
    for line in lines:
        if not line.strip():
            if not blank:
                cleaned.append("")
            blank = True
            continue
        cleaned.append(line)
        blank = False
    return "\n".join(cleaned).strip()


def _extract_fenced_code_blocks(text: str) -> list[CodeBlock]:
    blocks: list[CodeBlock] = []
    for match in _FENCED_CODE_RE.finditer(text):
        language = normalize_language(match.group(1)) or detect_programming_language(match.group(2))
        code = match.group(2).strip("\n")
        if code.strip():
            blocks.append(CodeBlock(language=language, code=code))
    return blocks


def _extract_loose_code_blocks(text: str, language: str | None) -> list[CodeBlock]:
    lines = text.split("\n")
    blocks: list[CodeBlock] = []
    current: list[str] = []
    for line in lines:
        if _looks_like_code_line(line):
            current.append(line)
            continue
        if line.strip() == "" and current:
            current.append("")
            continue
        _flush_loose_block(current, blocks, language)
        current = []
    _flush_loose_block(current, blocks, language)
    return blocks


def _flush_loose_block(lines: list[str], blocks: list[CodeBlock], language: str | None) -> None:
    if not lines:
        return
    non_empty = [line for line in lines if line.strip()]
    if len(non_empty) < 2:
        return
    code_like = sum(1 for line in non_empty if _CODE_LINE_RE.search(line))
    if code_like / len(non_empty) < 0.6:
        return
    code = "\n".join(lines).strip("\n")
    if code.strip():
        blocks.append(CodeBlock(language=language, code=code))


def _looks_like_code_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.startswith(
        ("#include", "def ", "class ", "function ", "const ", "let ", "var ", "import ", "from ", "package ", "func ")
    ):
        return True
    return bool(_CODE_LINE_RE.search(stripped)) and not stripped.endswith(("。", "！", "？"))


def _extract_labeled_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current_kind: str | None = None
    buffer: list[str] = []

    def flush() -> None:
        nonlocal buffer
        if current_kind is not None:
            value = "\n".join(buffer).strip()
            if value:
                sections.setdefault(current_kind, []).append(value)
        buffer = []

    for raw_line in text.split("\n"):
        match = _LABEL_PATTERN.match(raw_line)
        if match:
            flush()
            current_kind = _SECTION_LABELS[match.group("label")]
            rest = match.group("rest").strip()
            buffer = [rest] if rest else []
        elif current_kind is not None:
            if raw_line.strip() == "":
                flush()
                current_kind = None
            else:
                buffer.append(raw_line.rstrip())
    flush()
    return sections


def _join_section(values: list[str] | None) -> str | None:
    if not values:
        return None
    joined = "\n".join(item.strip() for item in values if item.strip()).strip()
    return joined or None


def _coerce_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (str, int, float)):
        text = str(value).strip()
        return text or None
    return None


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        if isinstance(item, str):
            text = item.strip()
            if text:
                result.append(text)
        elif isinstance(item, (int, float)):
            result.append(str(item))
        elif isinstance(item, dict):
            text = json.dumps(item, ensure_ascii=False)
            if text.strip():
                result.append(text)
    return result


def _coerce_confidence(value: Any, warnings: list[str]) -> float:
    if value is None:
        warnings.append("视觉模型未返回置信度，请检查识别结果")
        return 0.5
    try:
        number = float(value)
    except (TypeError, ValueError):
        warnings.append("视觉模型返回的置信度无效，请检查识别结果")
        return 0.5
    if number != number:  # NaN
        warnings.append("视觉模型返回的置信度无效，请检查识别结果")
        return 0.5
    return max(0.0, min(1.0, number))


def _coerce_code_blocks(value: Any) -> list[CodeBlock]:
    if not isinstance(value, list):
        return []
    blocks: list[CodeBlock] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        if not isinstance(code, str) or not code.strip():
            continue
        blocks.append(
            CodeBlock(
                language=normalize_language(_coerce_text(item.get("language"))),
                code=code.strip("\n"),
            )
        )
    return blocks


def _coerce_tables(value: Any) -> list[TableBlock]:
    if not isinstance(value, list):
        return []
    tables: list[TableBlock] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        raw_headers = item.get("headers")
        headers = (
            [str(cell) for cell in raw_headers if isinstance(cell, (str, int, float))]
            if isinstance(raw_headers, list)
            else []
        )
        rows: list[list[str]] = []
        raw_rows = item.get("rows")
        if isinstance(raw_rows, list):
            for row in raw_rows:
                if isinstance(row, list):
                    rows.append([str(cell) for cell in row if isinstance(cell, (str, int, float))])
        title = _coerce_text(item.get("title"))
        tables.append(TableBlock(title=title, headers=headers, rows=rows))
    return tables


def _coerce_diagrams(value: Any) -> list[DiagramBlock]:
    if not isinstance(value, list):
        return []
    diagrams: list[DiagramBlock] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            diagrams.append(DiagramBlock(kind=None, description=item.strip()))
        elif isinstance(item, dict):
            description = _coerce_text(item.get("description")) or ""
            kind = _coerce_text(item.get("kind"))
            if description or kind:
                diagrams.append(DiagramBlock(kind=kind, description=description))
    return diagrams
