"""V2.2 截图识别统一数据模型（图片、结构化识别结果与错误）。

安全约束：图片字节不进入 ``repr``/日志；数据 URL 解析前校验 MIME 与大小上限。
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field
from typing import Any, Literal

#: 与桌面端 ``SCREENSHOT_LIMITS`` 对齐的 Core 侧限制。
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 12 * 1024 * 1024
ALLOWED_IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/webp")

RecognitionSource = Literal["ocr", "vision", "ocr+vision", "none"]


class ImageValidationError(ValueError):
    """图片输入校验失败（错误码稳定、消息不包含图片内容）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ScreenshotImage:
    """单张待识别截图。

    ``data`` 使用 ``repr=False``，避免异常堆栈或调试输出泄露图片原始内容。
    """

    image_id: str
    mime_type: str
    data: bytes = field(repr=False)
    width: int | None = None
    height: int | None = None

    def size_bytes(self) -> int:
        return len(self.data)

    def to_data_url(self) -> str:
        payload = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{payload}"

    @classmethod
    def from_data_url(
        cls,
        data_url: str,
        *,
        image_id: str = "image",
        width: int | None = None,
        height: int | None = None,
    ) -> ScreenshotImage:
        """解析 ``data:image/...;base64,...`` 并校验类型与单图大小。"""
        if not isinstance(data_url, str):
            raise ImageValidationError("invalid_image_data", "图片数据格式无效")
        match = re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.*)$", data_url, re.DOTALL)
        if not match:
            raise ImageValidationError("invalid_image_data", "图片数据必须是 base64 图片 data URL")
        mime_type = match.group(1).lower()
        if mime_type not in ALLOWED_IMAGE_MIME_TYPES:
            raise ImageValidationError("unsupported_image_type", f"不支持的图片类型：{mime_type}")
        try:
            raw = base64.b64decode(match.group(2), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ImageValidationError("invalid_image_data", "图片 base64 数据无效") from exc
        if not raw:
            raise ImageValidationError("empty_image", "图片内容为空")
        if len(raw) > MAX_IMAGE_BYTES:
            raise ImageValidationError("image_too_large", "单张图片超过大小限制")
        return cls(image_id=image_id, mime_type=mime_type, data=raw, width=width, height=height)


def validate_screenshot_images(images: list[ScreenshotImage] | tuple[ScreenshotImage, ...]) -> None:
    """校验一组截图的非空、数量、类型与总大小；失败抛出 :class:`ImageValidationError`。"""
    if not images:
        raise ImageValidationError("no_images", "没有可识别的截图")
    if len(images) > MAX_IMAGES:
        raise ImageValidationError("too_many_images", f"最多支持 {MAX_IMAGES} 张截图")
    total = 0
    for image in images:
        if image.mime_type not in ALLOWED_IMAGE_MIME_TYPES:
            raise ImageValidationError("unsupported_image_type", f"不支持的图片类型：{image.mime_type}")
        if not image.data:
            raise ImageValidationError("empty_image", "图片内容为空")
        if len(image.data) > MAX_IMAGE_BYTES:
            raise ImageValidationError("image_too_large", "单张图片超过大小限制")
        total += len(image.data)
    if total > MAX_TOTAL_BYTES:
        raise ImageValidationError("total_size_exceeded", "截图总大小超过限制")


@dataclass
class CodeBlock:
    language: str | None
    code: str

    def to_dict(self) -> dict[str, Any]:
        return {"language": self.language, "code": self.code}


@dataclass
class TableBlock:
    title: str | None = None
    headers: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "headers": list(self.headers), "rows": [list(row) for row in self.rows]}


@dataclass
class DiagramBlock:
    kind: str | None = None
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "description": self.description}


@dataclass
class RecognitionResult:
    """OCR/Vision 统一结构化输出（字段名在 ``to_dict`` 中映射为 camelCase）。"""

    question_text: str = ""
    programming_language: str | None = None
    requirements: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    input_format: str | None = None
    output_format: str | None = None
    examples: list[str] = field(default_factory=list)
    code_blocks: list[CodeBlock] = field(default_factory=list)
    tables: list[TableBlock] = field(default_factory=list)
    diagrams: list[DiagramBlock] = field(default_factory=list)
    confidence: float = 0.0
    recognition_warnings: list[str] = field(default_factory=list)
    source: RecognitionSource = "none"
    ocr_latency_ms: float | None = None
    vision_latency_ms: float | None = None

    def __post_init__(self) -> None:
        try:
            value = float(self.confidence)
        except (TypeError, ValueError):
            value = 0.0
        if value != value:  # NaN
            value = 0.0
        self.confidence = max(0.0, min(1.0, value))
        self.recognition_warnings = _dedupe_strings(self.recognition_warnings)

    @property
    def uncertain(self) -> bool:
        """识别结果是否不确定：低置信度或存在任何识别警告。"""
        return self.confidence < 0.6 or bool(self.recognition_warnings)

    def add_warning(self, warning: str) -> None:
        text = warning.strip()
        if text and text not in self.recognition_warnings:
            self.recognition_warnings.append(text)

    def has_meaningful_content(self) -> bool:
        return bool(
            self.question_text.strip()
            or self.requirements
            or self.constraints
            or self.examples
            or self.code_blocks
            or self.tables
            or self.diagrams
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "questionText": self.question_text,
            "programmingLanguage": self.programming_language,
            "requirements": list(self.requirements),
            "constraints": list(self.constraints),
            "inputFormat": self.input_format,
            "outputFormat": self.output_format,
            "examples": list(self.examples),
            "codeBlocks": [block.to_dict() for block in self.code_blocks],
            "tables": [table.to_dict() for table in self.tables],
            "diagrams": [diagram.to_dict() for diagram in self.diagrams],
            "confidence": round(self.confidence, 4),
            "recognitionWarnings": list(self.recognition_warnings),
            "source": self.source,
            "uncertain": self.uncertain,
            "timings": {
                "ocrMs": None if self.ocr_latency_ms is None else round(self.ocr_latency_ms, 2),
                "visionMs": None if self.vision_latency_ms is None else round(self.vision_latency_ms, 2),
            },
        }


class RecognitionError(RuntimeError):
    """图片理解失败：错误码稳定、消息为面向用户的安全提示。"""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        retryable: bool = False,
        status: int | None = None,
    ) -> None:
        super().__init__(message or recognition_error_message(code))
        self.code = code
        self.message = message or recognition_error_message(code)
        self.retryable = retryable
        self.status = status


def recognition_error_message(code: str) -> str:
    messages = {
        "no_images": "没有可识别的截图",
        "too_many_images": "截图数量超过限制",
        "invalid_image_data": "图片数据格式无效",
        "unsupported_image_type": "不支持的图片类型，请使用 PNG/JPEG/WebP",
        "empty_image": "图片内容为空",
        "image_too_large": "图片超过大小限制",
        "total_size_exceeded": "截图总大小超过限制",
        "no_content": "图片中没有可识别的内容，请重新截图",
        "ocr_not_configured": "本地 OCR 未启用，请安装本地 OCR 引擎或配置视觉模型",
        "ocr_failed": "本地 OCR 识别失败，请重试或配置视觉模型补充识别",
        "ocr_init_failed": "本地 OCR 引擎初始化失败",
        "vision_not_configured": "视觉模型未配置，请先在本地配置视觉服务后再使用",
        "vision_timeout": "视觉识别超时，请稍后重试",
        "timeout": "识别超时，请稍后重试",
        "invalid_response": "视觉模型返回内容无法解析，请检查识别结果或重试",
        "auth_error": "视觉服务鉴权失败，请检查本地 API Key 配置",
        "rate_limited": "视觉服务请求过于频繁，请稍后重试",
        "upstream_unavailable": "视觉服务暂时不可用，请稍后重试",
        "network_error": "视觉服务网络连接失败，请检查网络或服务地址",
        "vision_failed": "视觉识别失败，请稍后重试",
        "invalid_request": "视觉识别请求无效",
        "not_found": "视觉服务地址或模型不存在，请检查本地配置",
        "payment_required": "视觉服务额度不足，请检查服务账户配置",
        "request_error": "视觉服务请求失败，请检查服务配置",
    }
    return messages.get(code, f"图片识别失败（{code}）")


def _dedupe_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = str(value).strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result
