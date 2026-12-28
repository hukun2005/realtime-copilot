"""V2.2 音频来源管理 HTTP API：鉴权、发现缓存、策略选择错误映射、状态与切换。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient


class FakeProcess:
    def __init__(self) -> None:
        self.pid = 5150
        self.returncode: int | None = None
        self.terminate_calls = 0
        self.kill_calls = 0
        self._exit = asyncio.Event()

    async def wait(self) -> int:
        await self._exit.wait()
        return self.returncode or 0

    def terminate(self) -> None:
        self.terminate_calls += 1
        if self.returncode is None:
            self.returncode = -15
        self._exit.set()

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -9
        self._exit.set()


def sidecar_payload(
    *,
    tencent_state: str = "APP_FOUND",
    app_found: bool = True,
    session_found: bool = False,
    loopback_supported: bool = True,
) -> dict[str, Any]:
    return {
        "supported": True,
        "platform": "windows",
        "windowsBuild": 26300,
        "scannedAt": 1_700_000_000_000,
        "processLoopback": {
            "supported": loopback_supported,
            "minimumBuild": 20348,
            "windowsBuild": 26300,
            "apiPresent": loopback_supported,
            "mode": "include_process_tree" if loopback_supported else "unavailable",
            "reason": None,
        },
        "devices": [
            {
                "deviceId": "speaker-a",
                "deviceName": "扬声器 A",
                "direction": "playback",
                "isDefault": True,
                "isAvailable": True,
                "state": "active",
                "supportedFormats": [],
                "lastSeenAt": 1,
            }
        ],
        "applications": [
            {
                "sourceId": "app:4321",
                "processId": 4321,
                "processName": "WeMeetApp.exe",
                "displayName": "腾讯会议",
                "isRunning": True,
                "hasAudioSession": session_found,
                "sessionState": "active" if session_found else "none",
                "isTencentMeeting": True,
                "isBrowser": False,
                "attribution": "tencent_meeting",
            }
        ],
        "audioSessions": [],
        "tencentMeeting": {
            "state": tencent_state,
            "appFound": app_found,
            "sessionFound": session_found,
            "audioActive": session_found,
            "captureAvailable": loopback_supported and session_found,
            "processLoopbackSupported": loopback_supported,
            "rootProcessId": 4321 if app_found else None,
            "captureProcessId": 4321 if app_found else None,
            "processes": [{"processId": 4321, "processName": "WeMeetApp.exe"}] if app_found else [],
            "sessions": [],
        },
        "browser": {"detected": False, "sessions": []},
        "warnings": [],
    }


class DiscoveryRunner:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls = 0

    async def __call__(self, command: list[str], timeout_seconds: float) -> tuple[int, str, str]:
        self.calls += 1
        return (0, json.dumps(self.payload), "")


def install_discovery(client: TestClient, payload: dict[str, Any] | None = None) -> DiscoveryRunner:
    runner = DiscoveryRunner(payload or sidecar_payload())
    discovery = client.app.state.audio_discovery
    discovery._platform = "win32"
    discovery._runner = runner
    discovery._cache = None
    discovery._last_good = None
    discovery._command = ["dotnet", "sidecar.dll"]
    object.__setattr__(client.app.state.capture._config, "sidecar_command", ["dotnet", "sidecar.dll"])
    return runner


def headers(token: str) -> dict[str, str]:
    return {"X-Copilot-Token": token}


def test_audio_endpoints_require_token(client: TestClient) -> None:
    for method, path in (
        ("get", "/api/audio/sources"),
        ("post", "/api/audio/scan"),
        ("post", "/api/audio/select"),
        ("get", "/api/audio/status"),
        ("post", "/api/audio/switch"),
    ):
        response = client.post(path, json={}) if method == "post" else client.get(path)
        assert response.status_code == 401, path


def test_sources_scan_cache_refresh_and_status_does_not_scan(client: TestClient, token: str) -> None:
    runner = install_discovery(client)

    first = client.get("/api/audio/sources", headers=headers(token))
    assert first.status_code == 200
    body = first.json()
    assert body["supported"] is True
    assert body["tencentMeeting"]["state"] == "APP_FOUND"
    assert body["devices"][0]["deviceId"] == "speaker-a"
    assert body["capture"]["state"] == "idle"
    assert body["selection"]["policy"] == "auto"
    assert runner.calls == 1

    cached = client.get("/api/audio/sources", headers=headers(token))
    assert cached.status_code == 200
    assert cached.json()["discovery"]["cached"] is True
    assert runner.calls == 1

    refreshed = client.get("/api/audio/sources?refresh=true", headers=headers(token))
    assert refreshed.status_code == 200
    assert refreshed.json()["discovery"]["cached"] is False
    assert runner.calls == 2

    scanned = client.post("/api/audio/scan", headers=headers(token))
    assert scanned.status_code == 200
    assert runner.calls == 3

    status = client.get("/api/audio/status", headers=headers(token))
    assert status.status_code == 200
    status_body = status.json()
    assert runner.calls == 3
    assert status_body["capture"]["state"] == "idle"
    assert status_body["tencentMeeting"]["state"] == "APP_FOUND"
    assert "audio" in status_body


def test_select_policy_success_and_error_mapping(client: TestClient, token: str) -> None:
    install_discovery(client, sidecar_payload(tencent_state="NOT_FOUND", app_found=False))

    selected = client.post(
        "/api/audio/select",
        headers=headers(token),
        json={"policy": "prefer_tencent_meeting"},
    )
    assert selected.status_code == 200
    assert selected.json()["selection"]["policy"] == "prefer_tencent_meeting"

    missing_app = client.post(
        "/api/audio/select",
        headers=headers(token),
        json={"policy": "manual_app", "sourceId": "app:404"},
    )
    assert missing_app.status_code == 404
    assert missing_app.json()["detail"]["code"] == "source_not_found"

    bad_policy = client.post(
        "/api/audio/select",
        headers=headers(token),
        json={"policy": "bogus"},
    )
    assert bad_policy.status_code == 400
    assert bad_policy.json()["detail"]["code"] == "invalid_policy"

    missing_device = client.post(
        "/api/audio/select",
        headers=headers(token),
        json={"policy": "manual_device", "deviceId": "nope"},
    )
    assert missing_device.status_code == 404
    assert missing_device.json()["detail"]["code"] == "device_not_found"
    # 失败的选择不改变当前策略。
    assert client.get("/api/audio/sources", headers=headers(token)).json()["selection"]["policy"] == "prefer_tencent_meeting"


def test_switch_stops_old_session_and_starts_with_policy(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_discovery(client, sidecar_payload(tencent_state="AUDIO_ACTIVE", session_found=True))
    spawned: list[FakeProcess] = []

    async def fake_exec(*argv: str, **kwargs: Any) -> FakeProcess:
        process = FakeProcess()
        spawned.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    first = client.post("/api/audio/switch", headers=headers(token), json={})
    assert first.status_code == 200
    first_body = first.json()
    assert len(spawned) == 1
    assert first_body["capture"]["state"] == "starting"
    assert first_body["capture"]["mode"] == "process"
    assert first_body["capture"]["requestedSource"]["sourceId"] == "tencent:4321"
    # 仅处于 starting 时不能把腾讯会议标记为已启动采集（必须等 sidecar 确认 capturing）。
    assert first_body["tencentMeeting"]["capturing"] is False
    assert first_body["tencentMeeting"]["state"] == "AUDIO_ACTIVE"

    # 快速切换：先完整停止旧会话（终止旧 sidecar），再启动新会话，不并发采集。
    second = client.post(
        "/api/audio/switch",
        headers=headers(token),
        json={"policy": "loopback_only", "mic": {"enabled": True}, "allowFallback": False},
    )
    assert second.status_code == 200
    second_body = second.json()
    assert len(spawned) == 2
    assert spawned[0].terminate_calls + spawned[0].kill_calls >= 1
    assert second_body["capture"]["state"] == "starting"
    assert second_body["capture"]["mode"] == "loopback"
    assert second_body["capture"]["requestedSource"]["sourceId"] == "device:default"
    assert second_body["selection"]["policy"] == "loopback_only"
    assert second_body["lastPlan"]["allowFallback"] is False


def test_switch_selection_error_does_not_restart(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_discovery(client)
    spawned: list[FakeProcess] = []

    async def fake_exec(*argv: str, **kwargs: Any) -> FakeProcess:
        process = FakeProcess()
        spawned.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    response = client.post(
        "/api/audio/switch",
        headers=headers(token),
        json={"policy": "manual_device", "deviceId": "missing-device"},
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "device_not_found"
    assert not spawned
