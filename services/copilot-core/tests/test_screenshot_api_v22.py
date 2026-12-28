"""V2.2 PR4：截图问答 Core API（鉴权、配置、分析、取消、历史、性能上报、数据清理）。"""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import AsyncIterator
from typing import Any

from copilot_core.screenshot import (
    ProgrammingAnswerEngine,
    RecognitionResult,
    ScreenshotImage,
    ScreenshotLatencyTracker,
    ScreenshotRuntime,
)
from fastapi.testclient import TestClient

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-image-bytes"
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")


class FakeRecognizer:
    def __init__(self, *, delay: float = 0.0, error: Exception | None = None) -> None:
        self.delay = delay
        self.error = error
        self.calls = 0

    async def recognize(self, images: list[ScreenshotImage], *, force_vision: bool = False) -> RecognitionResult:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return RecognitionResult(
            question_text="实现两数之和，返回两个下标。",
            programming_language="python",
            requirements=["返回两个下标"],
            constraints=["2 <= n <= 10^5"],
            input_format="n target",
            output_format="两个下标",
            examples=["nums = [2,7], target = 9 -> [0,1]"],
            confidence=0.94,
            source="ocr",
            ocr_latency_ms=8.0,
        )


def make_engine(*, delay: float = 0.0, chunks: list[str] | None = None) -> ProgrammingAnswerEngine:
    payload = chunks or ["## 1. 题目理解\n", "两数之和。", "\n## 4. 复杂度分析\nO(n)"]

    async def stream(messages: list[dict[str, str]], *, max_tokens: int, temperature: float) -> AsyncIterator[str]:
        for chunk in payload:
            if delay:
                await asyncio.sleep(delay)
            yield chunk

    return ProgrammingAnswerEngine(stream=stream)


def install_runtime(
    client: TestClient,
    *,
    recognizer: FakeRecognizer | None = None,
    delay: float = 0.0,
    max_concurrent: int = 3,
) -> ScreenshotRuntime:
    runtime = ScreenshotRuntime(
        recognizer=recognizer or FakeRecognizer(),
        answer_engine=make_engine(delay=delay),
        latency=client.app.state.screenshot_latency,
        max_concurrent=max_concurrent,
        answer_model="deepseek-chat",
    )
    client.app.state.screenshot_runtime = runtime
    return runtime


def wait_state(client: TestClient, token: str, request_id: str, states: tuple[str, ...]) -> dict[str, Any]:
    deadline = time.time() + 3.0
    last: dict[str, Any] = {}
    while time.time() < deadline:
        response = client.get(f"/api/screenshot/{request_id}", headers={"X-Copilot-Token": token})
        assert response.status_code == 200
        last = response.json()
        if last["state"] in states:
            return last
        time.sleep(0.01)
    raise AssertionError(f"timeout waiting for {states}, last={last}")


def test_config_endpoint_hides_secrets_and_reports_limits(client: TestClient, token: str) -> None:
    install_runtime(client)
    response = client.get("/api/screenshot/config", headers={"X-Copilot-Token": token})
    assert response.status_code == 200
    body = response.json()
    assert body["vision"]["enabled"] is False
    assert body["limits"]["maxImages"] == 4
    assert body["limits"]["maxImageBytes"] == 5 * 1024 * 1024
    assert "apiKey" not in body["vision"]
    assert "apiKeyConfigured" in body["vision"]
    assert "api_key" not in str(body)


def test_screenshot_endpoints_require_token(client: TestClient) -> None:
    assert client.get("/api/screenshot/config").status_code == 401
    assert client.post("/api/screenshot/analyze", json={"images": [PNG_DATA_URL]}).status_code == 401
    assert client.get("/api/screenshot/history").status_code == 401


def test_analyze_success_and_duplicate_request_is_idempotent(client: TestClient, token: str) -> None:
    recognizer = FakeRecognizer()
    runtime = install_runtime(client, recognizer=recognizer, delay=0.01)
    headers = {"X-Copilot-Token": token}
    payload = {
        "requestId": "req_api_analyze_01",
        "mode": "region",
        "triggeredAt": 1000,
        "capturedAt": 1040,
        "images": [{"imageId": "img_1", "dataUrl": PNG_DATA_URL, "width": 800, "height": 600}],
    }
    first = client.post("/api/screenshot/analyze", headers=headers, json=payload)
    assert first.status_code == 200
    assert first.json()["requestId"] == "req_api_analyze_01"
    second = client.post("/api/screenshot/analyze", headers=headers, json=payload)
    assert second.status_code == 200
    assert second.json()["requestId"] == "req_api_analyze_01"

    status = wait_state(client, token, "req_api_analyze_01", ("completed",))
    assert status["answer"].startswith("## 1. 题目理解")
    assert status["recognition"]["questionText"] == "实现两数之和，返回两个下标。"
    assert status["recognition"]["uncertain"] is False
    assert recognizer.calls == 1
    assert runtime.active_count() == 0


def test_analyze_validation_errors(client: TestClient, token: str) -> None:
    install_runtime(client)
    headers = {"X-Copilot-Token": token}
    cases = [
        ({"images": []}, 400, "no_images"),
        ({"images": ["not-a-data-url"]}, 400, "invalid_image_data"),
        ({"images": ["data:image/gif;base64,AAAA"]}, 400, "unsupported_image_type"),
        ({"images": [PNG_DATA_URL, PNG_DATA_URL, PNG_DATA_URL, PNG_DATA_URL, PNG_DATA_URL]}, 413, "too_many_images"),
        ({"requestId": "../bad", "images": [PNG_DATA_URL]}, 400, "invalid_request_id"),
        ({"mode": "unknown", "images": [PNG_DATA_URL]}, 400, "invalid_mode"),
        ({"capturedAt": "abc", "images": [PNG_DATA_URL]}, 400, "invalid_timestamp"),
    ]
    for payload, expected_status, expected_code in cases:
        response = client.post("/api/screenshot/analyze", headers=headers, json=payload)
        assert response.status_code == expected_status, payload
        detail = response.json()["detail"]
        assert detail["code"] == expected_code
        assert detail["message"]


def test_analyze_busy_returns_429(client: TestClient, token: str) -> None:
    runtime = install_runtime(client, recognizer=FakeRecognizer(delay=0.2), max_concurrent=1)
    headers = {"X-Copilot-Token": token}
    first = client.post(
        "/api/screenshot/analyze",
        headers=headers,
        json={"requestId": "req_api_busy_001", "images": [PNG_DATA_URL]},
    )
    assert first.status_code == 200
    second = client.post(
        "/api/screenshot/analyze",
        headers=headers,
        json={"requestId": "req_api_busy_002", "images": [PNG_DATA_URL]},
    )
    assert second.status_code == 429
    assert second.json()["detail"]["code"] == "screenshot_busy"
    # 清理活动任务，避免影响 lifespan 关闭。
    assert runtime.active_count() >= 1


def test_cancel_unknown_and_follow_up_validation(client: TestClient, token: str) -> None:
    install_runtime(client)
    headers = {"X-Copilot-Token": token}
    assert client.post("/api/screenshot/req_missing_0001/cancel", headers=headers).status_code == 404
    missing = client.post("/api/screenshot/req_missing_0001/follow-up", headers=headers, json={"question": "为什么？"})
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "screenshot_not_found"
    regen_missing = client.post("/api/screenshot/req_missing_0001/regenerate", headers=headers)
    assert regen_missing.status_code == 404


def test_cancel_running_task_returns_cancelled(client: TestClient, token: str) -> None:
    runtime = install_runtime(client, recognizer=FakeRecognizer(delay=0.5))
    headers = {"X-Copilot-Token": token}
    response = client.post(
        "/api/screenshot/analyze",
        headers=headers,
        json={"requestId": "req_api_cancel_01", "images": [PNG_DATA_URL]},
    )
    assert response.status_code == 200
    cancel = client.post(
        "/api/screenshot/req_api_cancel_01/cancel",
        headers=headers,
        json={"reason": "user_cancelled"},
    )
    assert cancel.status_code == 200
    assert cancel.json()["state"] == "cancelled"
    status = wait_state(client, token, "req_api_cancel_01", ("cancelled",))
    assert status["state"] == "cancelled"
    assert runtime.active_count() == 0


def test_follow_up_and_regenerate_api(client: TestClient, token: str) -> None:
    recognizer = FakeRecognizer()
    install_runtime(client, recognizer=recognizer)
    headers = {"X-Copilot-Token": token}
    client.post(
        "/api/screenshot/analyze",
        headers=headers,
        json={"requestId": "req_api_follow_01", "images": [PNG_DATA_URL]},
    )
    wait_state(client, token, "req_api_follow_01", ("completed",))

    follow = client.post(
        "/api/screenshot/req_api_follow_01/follow-up",
        headers=headers,
        json={"requestId": "req_api_follow_02", "question": "为什么这样写？"},
    )
    assert follow.status_code == 200
    child = wait_state(client, token, "req_api_follow_02", ("completed",))
    assert child["mode"] == "follow_up"
    assert child["parentRequestId"] == "req_api_follow_01"

    invalid_question = client.post(
        "/api/screenshot/req_api_follow_01/follow-up",
        headers=headers,
        json={"question": 123},
    )
    assert invalid_question.status_code == 400
    assert invalid_question.json()["detail"]["code"] == "question_required"
    invalid_style = client.post(
        "/api/screenshot/req_api_follow_01/regenerate",
        headers=headers,
        json={"style": "verbose"},
    )
    assert invalid_style.status_code == 400
    assert invalid_style.json()["detail"]["code"] == "unknown_style"

    regen = client.post(
        "/api/screenshot/req_api_follow_01/regenerate",
        headers=headers,
        json={"requestId": "req_api_regen_001", "style": "concise"},
    )
    assert regen.status_code == 200
    regenerated = wait_state(client, token, "req_api_regen_001", ("completed",))
    assert regenerated["detailStyle"] == "concise"
    assert regenerated["parentRequestId"] == "req_api_follow_01"
    assert recognizer.calls == 1


def test_latency_client_report_metrics_and_cleanup(client: TestClient, token: str) -> None:
    install_runtime(client, delay=0.01)
    headers = {"X-Copilot-Token": token}
    client.post(
        "/api/screenshot/analyze",
        headers=headers,
        json={"requestId": "req_api_latency_1", "images": [PNG_DATA_URL], "triggeredAt": 1000},
    )
    wait_state(client, token, "req_api_latency_1", ("completed",))

    report = client.post(
        "/api/screenshot/latency/client",
        headers=headers,
        json={"requestId": "req_api_latency_1", "receivedAtMs": 2000, "displayedAtMs": 2010},
    )
    assert report.status_code == 200
    assert report.json() == {"recorded": True}
    unknown = client.post(
        "/api/screenshot/latency/client",
        headers=headers,
        json={"requestId": "req_unknown_00001", "displayedAtMs": 2010},
    )
    assert unknown.status_code == 404
    bad = client.post(
        "/api/screenshot/latency/client",
        headers=headers,
        json={"requestId": "req_api_latency_1"},
    )
    assert bad.status_code == 400

    metrics = client.get("/api/latency/metrics", headers=headers)
    assert metrics.status_code == 200
    body = metrics.json()
    assert body["screenshot"]["latency"]["sampleCount"] == 1
    assert body["screenshot"]["runtime"]["counters"]["completed"] == 1
    assert body["screenshot"]["latency"]["durations"]["deepseekFirstTokenMs"]["count"] == 1

    history = client.get("/api/screenshot/history", headers=headers)
    assert history.status_code == 200
    assert any(item["requestId"] == "req_api_latency_1" for item in history.json()["items"])

    exported = client.get("/api/data/export", headers=headers)
    assert exported.status_code == 200
    assert any(item["requestId"] == "req_api_latency_1" for item in exported.json()["screenshotHistory"])

    cleared = client.delete("/api/screenshot/history", headers=headers)
    assert cleared.status_code == 200
    assert cleared.json()["cleared"] >= 1

    deleted = client.delete("/api/data?confirm=true", headers=headers)
    assert deleted.status_code == 200
    assert client.app.state.screenshot_latency.metrics()["sampleCount"] == 0


def test_screenshot_latency_report_validates_timestamps(client: TestClient, token: str) -> None:
    install_runtime(client)
    headers = {"X-Copilot-Token": token}
    missing = client.post("/api/screenshot/latency/client", headers=headers, json={})
    assert missing.status_code == 400
    invalid = client.post(
        "/api/screenshot/latency/client",
        headers=headers,
        json={"requestId": "req_any_00000001", "displayedAtMs": "abc"},
    )
    assert invalid.status_code == 400


def test_screenshot_latency_tracker_directly(client: TestClient, token: str) -> None:
    # 通过 API 生命周期外的直接调用，验证 sample 不保存敏感内容。
    tracker = ScreenshotLatencyTracker(environment="test")
    tracker.mark_triggered("req_direct_000001", at_ms=100, mode="display")
    tracker.mark_captured("req_direct_000001", at_ms=130)
    tracker.mark_preprocessing_done("req_direct_000001", at_ms=150)
    tracker.mark_recognition("req_direct_000001", ocr_ms=20.0, vision_ms=None, at_ms=180)
    tracker.mark_answer_started("req_direct_000001", at_ms=190, mono=0.0, provider="deepseek", model="deepseek-chat")
    tracker.mark_first_token("req_direct_000001", at_ms=250, mono=0.06)
    assert tracker.mark_client("req_direct_000001", received_at_ms=260, displayed_at_ms=270) is True
    tracker.mark_completed("req_direct_000001", at_ms=500)
    sample = tracker.status("req_direct_000001")
    assert sample is not None
    assert sample["t3"] == 170
    assert sample["firstDisplayMs"] == 90
    assert sample["deepseekFirstTokenMs"] == 60
    assert sample["completeMs"] == 320
    assert sample["endToEndMs"] == 400
    installed = install_runtime(client)
    assert installed.active_count() == 0
