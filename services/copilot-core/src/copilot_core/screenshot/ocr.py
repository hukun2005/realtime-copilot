"""V2.2 本地 OCR Provider。

默认使用可选依赖 ``rapidocr_onnxruntime``（或新版 ``rapidocr``）在本地识别截图，
不上传图片、不记录图片原始内容。引擎未安装时抛出 :class:`OcrNotConfigured`，
由上层识别器决定降级或提示用户；测试可注入自定义引擎，不依赖真实模型。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .models import ScreenshotImage


class OcrError(RuntimeError):
    def __init__(self, code: str, message: str | None = None, *, retryable: bool = False) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retryable = retryable


class OcrNotConfigured(OcrError):
    def __init__(self, reason: str = "local_ocr_not_installed") -> None:
        super().__init__("ocr_not_configured", f"local OCR not available: {reason}")
        self.reason = reason


@dataclass
class OcrResult:
    text: str
    confidence: float = 0.0
    provider: str = "rapidocr"
    warnings: list[str] = field(default_factory=list)
    needs_vision: bool = False
    latency_ms: float = 0.0


class OcrProvider(Protocol):
    async def recognize(self, images: Sequence[ScreenshotImage]) -> OcrResult: ...


class RapidOcrProvider:
    """RapidOCR 本地适配器。

    Args:
        engine: 已构造的本地 OCR 引擎（测试注入）。
        engine_factory: 延迟构造引擎的工厂；缺省按需导入 rapidocr。
        quality_threshold: 低于该置信度时标记 ``needs_vision``。
        min_text_length: 文本过短时标记 ``needs_vision``。
    """

    def __init__(
        self,
        *,
        engine: Any | None = None,
        engine_factory: Callable[[], Any] | None = None,
        quality_threshold: float = 0.72,
        min_text_length: int = 12,
    ) -> None:
        self._engine = engine
        self._engine_factory = engine_factory
        self._quality_threshold = max(0.0, min(1.0, quality_threshold))
        self._min_text_length = max(1, min_text_length)

    def _load_engine(self) -> Any:
        if self._engine is not None:
            return self._engine
        if self._engine_factory is not None:
            try:
                self._engine = self._engine_factory()
            except OcrError:
                raise
            except Exception as exc:
                raise OcrNotConfigured("engine_init_failed") from exc
            return self._engine
        for module_name, class_name in (
            ("rapidocr_onnxruntime", "RapidOCR"),
            ("rapidocr", "RapidOCR"),
        ):
            try:
                module = __import__(module_name, fromlist=[class_name])
                engine_cls = getattr(module, class_name)
            except (ImportError, AttributeError):
                continue
            try:
                self._engine = engine_cls()
            except Exception as exc:
                raise OcrNotConfigured("engine_init_failed") from exc
            return self._engine
        raise OcrNotConfigured("rapidocr_not_installed")

    async def recognize(self, images: Sequence[ScreenshotImage]) -> OcrResult:
        if not images:
            raise OcrError("no_images")
        started = time.perf_counter()
        try:
            engine = self._load_engine()
        except OcrError:
            raise
        except Exception as exc:
            raise OcrError("ocr_init_failed") from exc
        texts: list[str] = []
        scores: list[float] = []
        for image in images:
            try:
                raw = await asyncio.to_thread(engine, image.data)
                lines, line_scores = _parse_engine_output(raw)
            except OcrError:
                raise
            except Exception as exc:
                raise OcrError("ocr_failed") from exc
            texts.extend(line for line in lines if line.strip())
            scores.extend(line_scores)
        text = "\n".join(texts).strip()
        if not text:
            raise OcrError("no_content")
        confidence = sum(scores) / len(scores) if scores else 0.5
        confidence = max(0.0, min(1.0, confidence))
        needs_vision = confidence < self._quality_threshold or len(text) < self._min_text_length
        warnings = ["本地 OCR 置信度偏低，建议启用视觉模型或人工核对"] if needs_vision else []
        return OcrResult(
            text=text,
            confidence=confidence,
            provider="rapidocr",
            warnings=warnings,
            needs_vision=needs_vision,
            latency_ms=(time.perf_counter() - started) * 1000.0,
        )


def _parse_engine_output(raw: Any) -> tuple[list[str], list[float]]:
    """兼容 RapidOCR 不同版本的返回结构，只提取文本与置信度。"""
    payload = raw
    if isinstance(raw, tuple) and len(raw) == 2 and not isinstance(raw[0], str):
        payload = raw[0]
    if isinstance(payload, dict):
        return _extract_fields(payload.get("txts") or payload.get("texts") or [], payload.get("scores") or [])
    if hasattr(payload, "txts"):
        return _extract_fields(list(payload.txts or []), list(getattr(payload, "scores", None) or []))
    if not isinstance(payload, (list, tuple)):
        return [], []
    texts: list[str] = []
    scores: list[float] = []
    for item in payload:
        text = ""
        score: Any = None
        if isinstance(item, dict):
            text = str(item.get("txt") or item.get("text") or "")
            score = item.get("score")
        elif isinstance(item, (list, tuple)):
            if len(item) >= 3:
                text = str(item[1])
                score = item[2]
            elif len(item) == 2:
                text = str(item[0])
                score = item[1]
        if not text.strip():
            continue
        texts.append(text)
        if isinstance(score, (int, float)):
            scores.append(float(score))
    return texts, scores


def _extract_fields(texts: Any, scores: Any) -> tuple[list[str], list[float]]:
    lines: list[str] = []
    values: list[float] = []
    if isinstance(texts, (list, tuple)):
        for text in texts:
            value = str(text)
            if value.strip():
                lines.append(value)
    if isinstance(scores, (list, tuple)):
        for score in scores:
            if isinstance(score, (int, float)):
                values.append(float(score))
    return lines, values
