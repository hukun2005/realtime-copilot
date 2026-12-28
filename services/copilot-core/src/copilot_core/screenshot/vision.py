"""V2.2 独立 Vision Provider 接口与 OpenAI 兼容实现。

重要约束：
- 不假设现有 DeepSeek 文本 Provider 支持图片输入；视觉能力必须由用户显式配置。
- 只有 ``RTC_VISION_ENABLED`` 开启时才允许创建真实远程 Provider；API Key 只从环境变量
  读取，不写入代码、日志或返回值；日志与异常只包含错误码，不包含图片内容或密钥。
- 上传前校验图片类型、数量与大小，默认 URL/Key/模型均可替换。
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from .models import (
    MAX_IMAGES,
    MAX_TOTAL_BYTES,
    ImageValidationError,
    ScreenshotImage,
    recognition_error_message,
    validate_screenshot_images,
)

DEFAULT_VISION_MODEL = "gpt-4o-mini"
DEFAULT_VISION_TIMEOUT_SECONDS = 30.0
VISION_PRIVACY_NOTICE = (
    "启用视觉识别后，当前截图图片会发送到本地配置的视觉服务地址；"
    "默认仅使用本地 OCR，不上传截图。请确认目标服务符合你的隐私要求。"
)


class VisionError(RuntimeError):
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


class VisionNotConfigured(VisionError):
    def __init__(self, reason: str = "vision_not_configured") -> None:
        super().__init__("vision_not_configured", f"vision provider not configured: {reason}")
        self.reason = reason


@dataclass(frozen=True)
class VisionConfig:
    enabled: bool = False
    provider: str = "openai_compatible"
    base_url: str | None = None
    model: str = DEFAULT_VISION_MODEL
    api_key_env: str = "RTC_VISION_API_KEY"
    timeout_seconds: float = DEFAULT_VISION_TIMEOUT_SECONDS
    max_images: int = MAX_IMAGES

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> VisionConfig:
        values = os.environ if env is None else env
        enabled = _parse_bool(values.get("RTC_VISION_ENABLED", "0"))
        base_url = (values.get("RTC_VISION_BASE_URL") or "").strip() or None
        model = (values.get("RTC_VISION_MODEL") or DEFAULT_VISION_MODEL).strip() or DEFAULT_VISION_MODEL
        provider = (values.get("RTC_VISION_PROVIDER") or "openai_compatible").strip().lower()
        api_key_env = (values.get("RTC_VISION_API_KEY_ENV") or "RTC_VISION_API_KEY").strip()
        try:
            timeout = float(values.get("RTC_VISION_TIMEOUT_SECONDS", str(DEFAULT_VISION_TIMEOUT_SECONDS)))
        except ValueError:
            timeout = DEFAULT_VISION_TIMEOUT_SECONDS
        timeout = max(1.0, min(120.0, timeout))
        try:
            max_images = int(values.get("RTC_VISION_MAX_IMAGES", str(MAX_IMAGES)))
        except ValueError:
            max_images = MAX_IMAGES
        max_images = max(1, min(MAX_IMAGES, max_images))
        return cls(
            enabled=enabled,
            provider=provider,
            base_url=base_url,
            model=model,
            api_key_env=api_key_env,
            timeout_seconds=timeout,
            max_images=max_images,
        )

    def api_key_configured(self, env: Mapping[str, str] | None = None) -> bool:
        values = os.environ if env is None else env
        return bool(values.get(self.api_key_env, "").strip())

    def describe(self, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        """返回可安全展示/写入配置报告的公开信息（绝不包含 API Key）。"""
        values = os.environ if env is None else env
        return {
            "enabled": self.enabled,
            "provider": self.provider,
            "baseUrl": _safe_base_url(self.base_url),
            "model": self.model,
            "apiKeyConfigured": self.api_key_configured(values),
            "timeoutSeconds": self.timeout_seconds,
            "maxImages": self.max_images,
            "localOnly": not self.enabled,
            "privacyNotice": VISION_PRIVACY_NOTICE,
        }


@dataclass
class VisionResponse:
    content: str
    provider: str = "openai_compatible"
    model: str = DEFAULT_VISION_MODEL
    latency_ms: float = 0.0
    usage: dict[str, Any] | None = None


class VisionProvider(Protocol):
    async def understand(self, *, images: Sequence[ScreenshotImage], prompt: str) -> VisionResponse: ...


class NotConfiguredVisionProvider:
    """工厂在启用视觉但缺少 Key/地址时注入的占位实现，保证识别器可安全降级。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def understand(self, *, images: Sequence[ScreenshotImage], prompt: str) -> VisionResponse:
        raise VisionNotConfigured(self.reason)


class OpenAICompatibleVisionProvider:
    """OpenAI 兼容 ``/chat/completions`` 视觉接口。

    Args:
        api_key: 显式 Key；缺省从 ``api_key_env`` 指定的环境变量读取。
        base_url: 兼容服务地址；缺省读取 ``RTC_VISION_BASE_URL``。
        model: 图像理解模型名。
        timeout_seconds: 单次请求超时。
        transport: 测试注入的 ``httpx`` 传输层。
        env: 测试注入的环境变量映射。
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        api_key_env: str = "RTC_VISION_API_KEY",
        max_images: int = MAX_IMAGES,
        max_total_bytes: int = MAX_TOTAL_BYTES,
        max_tokens: int = 1600,
        env: Mapping[str, str] | None = None,
    ) -> None:
        values = os.environ if env is None else env
        resolved_key = api_key if api_key is not None else values.get(api_key_env)
        if not resolved_key or not str(resolved_key).strip():
            raise VisionNotConfigured("missing_api_key")
        resolved_base = (base_url if base_url is not None else values.get("RTC_VISION_BASE_URL")) or ""
        resolved_base = resolved_base.strip().rstrip("/")
        if not resolved_base:
            raise VisionNotConfigured("missing_base_url")
        resolved_model = (model or values.get("RTC_VISION_MODEL") or DEFAULT_VISION_MODEL).strip()
        try:
            resolved_timeout = (
                float(timeout_seconds)
                if timeout_seconds is not None
                else float(values.get("RTC_VISION_TIMEOUT_SECONDS", str(DEFAULT_VISION_TIMEOUT_SECONDS)))
            )
        except ValueError:
            resolved_timeout = DEFAULT_VISION_TIMEOUT_SECONDS
        self._api_key = str(resolved_key).strip()
        self.base_url = resolved_base
        self.model = resolved_model or DEFAULT_VISION_MODEL
        self.timeout_seconds = max(1.0, min(120.0, resolved_timeout))
        self.max_images = max(1, min(MAX_IMAGES, max_images))
        self.max_total_bytes = max(1, max_total_bytes)
        self.max_tokens = max(64, max_tokens)
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(self.timeout_seconds),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2, keepalive_expiry=30.0),
        )

    def __repr__(self) -> str:
        return f"OpenAICompatibleVisionProvider(model={self.model!r}, base_url={_safe_base_url(self.base_url)!r})"

    async def __aenter__(self) -> OpenAICompatibleVisionProvider:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    def describe(self) -> dict[str, Any]:
        return {
            "provider": "openai_compatible",
            "baseUrl": _safe_base_url(self.base_url),
            "model": self.model,
            "uploadsImages": True,
            "privacyNotice": VISION_PRIVACY_NOTICE,
        }

    async def understand(self, *, images: Sequence[ScreenshotImage], prompt: str) -> VisionResponse:
        image_list = list(images)
        try:
            validate_screenshot_images(image_list)
        except ImageValidationError as exc:
            raise VisionError(exc.code, exc.message) from exc
        if len(image_list) > self.max_images:
            raise VisionError("too_many_images", f"vision provider supports at most {self.max_images} images")
        if sum(len(image.data) for image in image_list) > self.max_total_bytes:
            raise VisionError("total_size_exceeded", "screenshots exceed vision provider size limit")
        if not prompt.strip():
            raise VisionError("invalid_request", "vision prompt is empty")
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for image in image_list:
            content.append({"type": "image_url", "image_url": {"url": image.to_data_url()}})
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        started = time.perf_counter()
        try:
            async with asyncio.timeout(self.timeout_seconds):
                response = await self._client.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=payload,
                )
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise VisionError("timeout", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise VisionError("network_error", retryable=True) from exc
        except VisionError:
            raise
        except Exception as exc:
            raise VisionError("vision_failed") from exc
        latency_ms = (time.perf_counter() - started) * 1000.0
        if response.status_code >= 400:
            raise _http_error(response.status_code)
        try:
            body = response.json()
            text = _extract_message_text(body)
        except VisionError:
            raise
        except Exception as exc:
            raise VisionError("invalid_response") from exc
        if not text.strip():
            raise VisionError("invalid_response")
        usage = body.get("usage") if isinstance(body, dict) else None
        return VisionResponse(
            content=text,
            provider="openai_compatible",
            model=self.model,
            latency_ms=latency_ms,
            usage=usage if isinstance(usage, dict) else None,
        )


def _http_error(status: int) -> VisionError:
    if status in (401, 403):
        return VisionError("auth_error", status=status)
    if status == 402:
        return VisionError("payment_required", status=status)
    if status == 404:
        return VisionError("not_found", status=status)
    if status == 429:
        return VisionError("rate_limited", status=status, retryable=True)
    if status >= 500:
        return VisionError("upstream_unavailable", status=status, retryable=True)
    return VisionError("request_error", status=status)


def _extract_message_text(body: Any) -> str:
    if not isinstance(body, dict):
        raise VisionError("invalid_response")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise VisionError("invalid_response")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise VisionError("invalid_response")
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts).strip()
    raise VisionError("invalid_response")


def _safe_base_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc:
        return None
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path.rstrip("/"), "", ""))


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}
