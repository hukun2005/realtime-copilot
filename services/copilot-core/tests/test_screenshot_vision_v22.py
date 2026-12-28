"""V2.2 Vision Provider 与图片校验测试（使用 MockTransport，不访问真实网络）。"""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from copilot_core.screenshot import (
    MAX_IMAGES,
    OpenAICompatibleVisionProvider,
    ScreenshotImage,
    VisionConfig,
    VisionError,
    VisionNotConfigured,
    describe_screenshot_ai,
)
from copilot_core.screenshot.models import ImageValidationError, validate_screenshot_images

KEY = "sk-test-secret-do-not-leak"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def make_image(image_id: str = "img_1", data: bytes = PNG_BYTES) -> ScreenshotImage:
    return ScreenshotImage(image_id=image_id, mime_type="image/png", data=data)


def make_provider(handler, **kwargs) -> tuple[OpenAICompatibleVisionProvider, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    transport = httpx.MockTransport(wrapped)
    provider = OpenAICompatibleVisionProvider(
        api_key=KEY,
        base_url="https://vision.example.test/v1/",
        model="vision-test-model",
        timeout_seconds=5.0,
        transport=transport,
        **kwargs,
    )
    return provider, requests


def ok_response(content: str = '{"questionText": "题目"}') -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 10}},
    )


async def test_vision_config_is_opt_in_and_never_exposes_key() -> None:
    env = {"RTC_VISION_ENABLED": "1", "RTC_VISION_API_KEY": KEY, "RTC_VISION_BASE_URL": "https://user:pass@vision.example.test/v1"}
    config = VisionConfig.from_env(env)
    described = config.describe(env)
    assert described["enabled"] is True
    assert described["apiKeyConfigured"] is True
    assert described["baseUrl"] == "https://vision.example.test/v1"
    assert described["localOnly"] is False
    assert "隐私" in described["privacyNotice"] or "上传" in described["privacyNotice"]
    assert KEY not in json.dumps(described, ensure_ascii=False)
    assert "pass" not in json.dumps(described, ensure_ascii=False)

    default = VisionConfig.from_env({})
    assert default.enabled is False
    assert default.describe({})["localOnly"] is True
    assert describe_screenshot_ai({})["localOnly"] is True
    assert describe_screenshot_ai({})["vision"]["apiKeyConfigured"] is False

    clamped = VisionConfig.from_env(
        {"RTC_VISION_ENABLED": "yes", "RTC_VISION_TIMEOUT_SECONDS": "999", "RTC_VISION_MAX_IMAGES": "99"}
    )
    assert clamped.timeout_seconds == 120.0
    assert clamped.max_images == MAX_IMAGES

    fallback = VisionConfig.from_env({"RTC_VISION_TIMEOUT_SECONDS": "abc", "RTC_VISION_MAX_IMAGES": "abc"})
    assert fallback.timeout_seconds == 30.0
    assert fallback.max_images == MAX_IMAGES


def test_vision_provider_requires_explicit_key_and_base_url() -> None:
    with pytest.raises(VisionNotConfigured) as missing_key:
        OpenAICompatibleVisionProvider(base_url="https://vision.example.test/v1", env={})
    assert missing_key.value.code == "vision_not_configured"
    assert missing_key.value.reason == "missing_api_key"

    with pytest.raises(VisionNotConfigured) as missing_url:
        OpenAICompatibleVisionProvider(api_key=KEY, env={})
    assert missing_url.value.reason == "missing_base_url"


async def test_vision_sends_data_urls_and_parses_response() -> None:
    provider, requests = make_provider(lambda request: ok_response('{"questionText": "hello"}'))
    response = await provider.understand(images=[make_image()], prompt="分析图片")
    assert response.content == '{"questionText": "hello"}'
    assert response.model == "vision-test-model"
    assert response.provider == "openai_compatible"
    assert response.latency_ms >= 0
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == "https://vision.example.test/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    payload = json.loads(request.content.decode("utf-8"))
    assert payload["model"] == "vision-test-model"
    assert payload["stream"] is False
    content = payload["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "分析图片"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert provider.describe()["uploadsImages"] is True
    assert KEY not in repr(provider)
    assert KEY not in json.dumps(provider.describe(), ensure_ascii=False)
    await provider.close()


async def test_vision_supports_multiple_images_and_list_content_parts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": [{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}]}}]},
        )

    provider, requests = make_provider(handler)
    response = await provider.understand(
        images=[make_image("a"), make_image("b", PNG_BYTES + b"x")],
        prompt="多图分析",
    )
    assert response.content == "第一段第二段"
    payload = json.loads(requests[0].content.decode("utf-8"))
    image_parts = [part for part in payload["messages"][0]["content"] if part["type"] == "image_url"]
    assert len(image_parts) == 2
    await provider.close()


async def test_vision_error_mapping_and_no_secret_leak() -> None:
    cases = [
        (401, "auth_error", False),
        (402, "payment_required", False),
        (403, "auth_error", False),
        (404, "not_found", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
        (400, "request_error", False),
    ]
    for status, code, retryable in cases:
        provider, _ = make_provider(lambda request, s=status: httpx.Response(s, json={"error": "x"}))
        with pytest.raises(VisionError) as raised:
            await provider.understand(images=[make_image()], prompt="p")
        assert raised.value.code == code
        assert raised.value.status == status
        assert raised.value.retryable is retryable
        assert KEY not in str(raised.value)
        await provider.close()


async def test_vision_timeout_and_network_errors() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    provider, _ = make_provider(timeout_handler)
    with pytest.raises(VisionError) as timeout_error:
        await provider.understand(images=[make_image()], prompt="p")
    assert timeout_error.value.code == "timeout"
    assert timeout_error.value.retryable is True
    await provider.close()

    def slow_handler(request: httpx.Request) -> httpx.Response:
        raise TimeoutError("event loop timeout")

    slow_provider, _ = make_provider(slow_handler)
    with pytest.raises(VisionError) as slow_error:
        await slow_provider.understand(images=[make_image()], prompt="p")
    assert slow_error.value.code == "timeout"
    await slow_provider.close()

    def network_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    network_provider, _ = make_provider(network_handler)
    with pytest.raises(VisionError) as network_error:
        await network_provider.understand(images=[make_image()], prompt="p")
    assert network_error.value.code == "network_error"
    assert network_error.value.retryable is True
    await network_provider.close()


async def test_vision_invalid_responses_and_empty_prompt() -> None:
    for response in (
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": None}}]}),
    ):
        provider, _ = make_provider(lambda request, r=response: r)
        with pytest.raises(VisionError) as raised:
            await provider.understand(images=[make_image()], prompt="p")
        assert raised.value.code == "invalid_response"
        await provider.close()

    provider, requests = make_provider(lambda request: ok_response())
    with pytest.raises(VisionError) as empty_prompt:
        await provider.understand(images=[make_image()], prompt="   ")
    assert empty_prompt.value.code == "invalid_request"
    assert requests == []
    await provider.close()


async def test_vision_validates_images_before_upload() -> None:
    provider, requests = make_provider(lambda request: ok_response(), max_images=1)
    with pytest.raises(VisionError) as too_many:
        await provider.understand(images=[make_image("a"), make_image("b")], prompt="p")
    assert too_many.value.code == "too_many_images"
    with pytest.raises(VisionError) as no_images:
        await provider.understand(images=[], prompt="p")
    assert no_images.value.code == "no_images"
    bad_type = ScreenshotImage(image_id="x", mime_type="image/svg+xml", data=b"<svg/>")
    with pytest.raises(VisionError) as unsupported:
        await provider.understand(images=[bad_type], prompt="p")
    assert unsupported.value.code == "unsupported_image_type"
    with pytest.raises(VisionError) as empty_image:
        await provider.understand(images=[ScreenshotImage(image_id="e", mime_type="image/png", data=b"")], prompt="p")
    assert empty_image.value.code == "empty_image"
    assert requests == []
    await provider.close()

    small_provider, small_requests = make_provider(lambda request: ok_response(), max_total_bytes=10)
    with pytest.raises(VisionError) as too_large:
        await small_provider.understand(images=[make_image()], prompt="p")
    assert too_large.value.code == "total_size_exceeded"
    assert small_requests == []
    await small_provider.close()


def test_image_models_validate_and_redact_data() -> None:
    data_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
    image = ScreenshotImage.from_data_url(data_url, image_id="shot_1", width=100, height=80)
    assert image.image_id == "shot_1"
    assert image.mime_type == "image/png"
    assert image.size_bytes() == len(PNG_BYTES)
    assert image.width == 100
    assert image.to_data_url() == data_url
    assert "PNG" not in repr(image)
    assert base64.b64encode(PNG_BYTES).decode("ascii")[:12] not in repr(image)
    validate_screenshot_images([image])

    with pytest.raises(ImageValidationError) as not_data_url:
        ScreenshotImage.from_data_url("https://example.test/a.png")
    assert not_data_url.value.code == "invalid_image_data"
    with pytest.raises(ImageValidationError) as invalid_base64:
        ScreenshotImage.from_data_url("data:image/png;base64,@@@")
    assert invalid_base64.value.code == "invalid_image_data"
    with pytest.raises(ImageValidationError) as empty_payload:
        ScreenshotImage.from_data_url("data:image/png;base64,")
    assert empty_payload.value.code == "empty_image"
    with pytest.raises(ImageValidationError) as unsupported:
        ScreenshotImage.from_data_url("data:image/gif;base64,AAAA")
    assert unsupported.value.code == "unsupported_image_type"
    with pytest.raises(ImageValidationError) as too_large:
        ScreenshotImage.from_data_url(
            "data:image/png;base64," + base64.b64encode(b"x" * (5 * 1024 * 1024 + 1)).decode("ascii")
        )
    assert too_large.value.code == "image_too_large"

    with pytest.raises(ImageValidationError) as empty_list:
        validate_screenshot_images([])
    assert empty_list.value.code == "no_images"
    with pytest.raises(ImageValidationError) as too_many:
        validate_screenshot_images([image] * (MAX_IMAGES + 1))
    assert too_many.value.code == "too_many_images"
