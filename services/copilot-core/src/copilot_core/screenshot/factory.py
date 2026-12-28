"""V2.2 截图识别装配：从环境变量构造 OCR/Vision Provider。

默认仅启用本地 OCR，不发起任何远程图片上传；视觉能力必须显式配置
``RTC_VISION_ENABLED`` + ``RTC_VISION_BASE_URL`` + API Key 环境变量。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from .ocr import OcrError, OcrProvider, RapidOcrProvider
from .recognizer import ProblemRecognizer
from .vision import (
    NotConfiguredVisionProvider,
    OpenAICompatibleVisionProvider,
    VisionConfig,
    VisionNotConfigured,
    VisionProvider,
)

_SUPPORTED_VISION_PROVIDERS = ("openai_compatible", "openai")


def build_ocr_provider(
    *,
    name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> OcrProvider | None:
    values = os.environ if env is None else env
    provider = (name or values.get("RTC_OCR_PROVIDER") or "rapidocr").strip().lower()
    if provider in ("", "none", "off", "disabled"):
        return None
    if provider in ("rapidocr", "rapidocr_onnxruntime", "local"):
        return RapidOcrProvider()
    raise OcrError("ocr_provider_unknown", f"unknown OCR provider: {provider}")


def build_vision_provider(
    config: VisionConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> VisionProvider | None:
    """按显式配置构造视觉 Provider；缺少 Key/地址时返回占位实现以便安全降级。"""
    values = os.environ if env is None else env
    if not config.enabled:
        return None
    try:
        if config.provider not in _SUPPORTED_VISION_PROVIDERS:
            raise VisionNotConfigured("unsupported_provider")
        api_key = values.get(config.api_key_env, "").strip()
        if not api_key:
            raise VisionNotConfigured("missing_api_key")
        if not config.base_url:
            raise VisionNotConfigured("missing_base_url")
        return OpenAICompatibleVisionProvider(
            api_key=api_key,
            base_url=config.base_url,
            model=config.model,
            timeout_seconds=config.timeout_seconds,
            api_key_env=config.api_key_env,
            max_images=config.max_images,
            env=values,
        )
    except VisionNotConfigured as exc:
        return NotConfiguredVisionProvider(exc.reason)


def build_screenshot_recognizer(
    *,
    env: Mapping[str, str] | None = None,
    ocr_provider: OcrProvider | None = None,
    vision_provider: VisionProvider | None = None,
) -> ProblemRecognizer:
    values = os.environ if env is None else env
    config = VisionConfig.from_env(values)
    ocr = ocr_provider if ocr_provider is not None else build_ocr_provider(env=values)
    if vision_provider is not None:
        vision: VisionProvider | None = vision_provider
        vision_enabled = True
    elif config.enabled:
        vision = build_vision_provider(config, env=values)
        vision_enabled = True
    else:
        vision = None
        vision_enabled = False
    return ProblemRecognizer(ocr=ocr, vision=vision, vision_enabled=vision_enabled)


def describe_screenshot_ai(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """可安全通过 API 返回的截图 AI 配置（不包含 API Key）。"""
    values = os.environ if env is None else env
    config = VisionConfig.from_env(values)
    ocr_provider = (values.get("RTC_OCR_PROVIDER") or "rapidocr").strip().lower() or "rapidocr"
    return {
        "ocrProvider": ocr_provider,
        "ocrLocalOnly": True,
        "vision": config.describe(values),
        "localOnly": not config.enabled,
    }
