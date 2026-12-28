"""V2.2 音频来源发现：sidecar 解析、缓存、并发合并、截断与失败保留旧结果。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from copilot_core.audio.discovery import (
    MAX_APPLICATIONS,
    MAX_DEVICES,
    MAX_TEXT,
    MAX_WARNINGS,
    AudioDiscoveryService,
    DiscoveryError,
)


def raw_snapshot(**overrides: Any) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "supported": True,
        "platform": "windows",
        "windowsBuild": 26300,
        "scannedAt": 1_700_000_000_000,
        "durationMs": 42,
        "processLoopback": {
            "supported": True,
            "minimumBuild": 20348,
            "windowsBuild": 26300,
            "apiPresent": True,
            "mode": "include_process_tree",
            "reason": None,
        },
        "devices": [
            {
                "deviceId": "dev-1",
                "deviceName": "扬声器 (Realtek)",
                "deviceType": "render",
                "direction": "playback",
                "state": "active",
                "isDefault": True,
                "isAvailable": True,
                "supportedFormats": [{"sampleRate": 48000, "channels": 2, "bitsPerSample": 32}],
                "lastSeenAt": 1_700_000_000_000,
            }
        ],
        "applications": [
            {
                "sourceId": "app:4321",
                "processId": 4321,
                "processName": "WeMeetApp.exe",
                "displayName": "腾讯会议",
                "isRunning": True,
                "hasAudioSession": True,
                "sessionState": "active",
                "isTencentMeeting": True,
                "isBrowser": False,
                "attribution": "tencent_meeting",
            }
        ],
        "audioSessions": [{"sessionId": "s1", "processId": 4321}],
        "tencentMeeting": {
            "state": "SESSION_FOUND",
            "appFound": True,
            "sessionFound": True,
            "audioActive": False,
            "captureAvailable": True,
            "processLoopbackSupported": True,
            "rootProcessId": 4321,
            "captureProcessId": 4321,
            "processes": [{"processId": 4321, "processName": "WeMeetApp.exe"}],
            "sessions": [{"sessionId": "s1", "processId": 4321}],
        },
        "browser": {"detected": False, "sessions": []},
        "warnings": [],
    }
    snapshot.update(overrides)
    return snapshot


class FakeRunner:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.calls = 0
        self.commands: list[list[str]] = []
        self.timeouts: list[float] = []

    async def __call__(self, command: list[str], timeout_seconds: float) -> tuple[int, str, str]:
        self.calls += 1
        self.commands.append(list(command))
        self.timeouts.append(timeout_seconds)
        response = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        if callable(response):
            return await response(command, timeout_seconds)
        return response


def ok(snapshot: dict[str, Any] | None = None) -> tuple[int, str, str]:
    return (0, json.dumps(snapshot or raw_snapshot()), "")


async def test_scan_parses_sidecar_output_and_caches_within_ttl() -> None:
    runner = FakeRunner([ok()])
    service = AudioDiscoveryService(["sidecar", "--control"], platform="win32", runner=runner, ttl_seconds=60)

    first = await service.scan()
    assert first["supported"] is True
    assert first["devices"][0]["deviceId"] == "dev-1"
    assert first["tencentMeeting"]["state"] == "SESSION_FOUND"
    assert first["tencentMeeting"]["capturing"] is False
    assert first["tencentMeeting"]["dataReceived"] is False
    assert first["discovery"] == {
        "source": "sidecar",
        "cached": False,
        "stale": False,
        "durationMs": first["durationMs"],
        "error": None,
    }
    assert runner.commands == [["sidecar", "--control"]]
    assert runner.timeouts == [10.0]

    second = await service.scan()
    assert runner.calls == 1
    assert second["discovery"]["cached"] is True
    assert second["discovery"]["durationMs"] == 0
    assert service.cache_status()["cached"] is True
    assert service.last_snapshot is not None
    assert service.last_snapshot["processLoopback"]["supported"] is True

    forced = await service.scan(force=True)
    assert runner.calls == 2
    assert forced["discovery"]["cached"] is False


async def test_concurrent_scans_are_coalesced_into_one_sidecar_call() -> None:
    gate = asyncio.Event()

    async def slow(command: list[str], timeout_seconds: float) -> tuple[int, str, str]:
        await gate.wait()
        return ok()

    runner = FakeRunner([slow])
    service = AudioDiscoveryService(["sidecar"], platform="win32", runner=runner, ttl_seconds=60)
    tasks = [asyncio.create_task(service.scan()) for _ in range(5)]
    await asyncio.sleep(0.01)
    gate.set()
    results = await asyncio.gather(*tasks)

    assert runner.calls == 1
    assert all(item["devices"][0]["deviceId"] == "dev-1" for item in results)
    assert sum(1 for item in results if item["discovery"]["cached"] is False) == 1


async def test_non_windows_reports_explicit_error_without_running_sidecar() -> None:
    runner = FakeRunner([ok()])
    service = AudioDiscoveryService(["sidecar"], platform="linux", runner=runner)

    result = await service.scan()

    assert runner.calls == 0
    assert result["supported"] is False
    assert result["platform"] == "linux"
    assert result["devices"] == []
    assert result["tencentMeeting"]["state"] == "UNKNOWN"
    assert result["tencentMeeting"]["failureCode"] == "unsupported_platform"
    assert result["discovery"]["error"]["code"] == "unsupported_platform"
    assert result["processLoopback"]["supported"] is False


async def test_empty_sidecar_command_reports_unavailable() -> None:
    runner = FakeRunner([ok()])
    service = AudioDiscoveryService([], platform="win32", runner=runner)

    result = await service.scan()

    assert runner.calls == 0
    assert result["supported"] is False
    assert result["discovery"]["error"]["code"] == "discovery_unavailable"
    assert service.last_snapshot is None


async def test_sidecar_failures_are_reported_with_stable_codes() -> None:
    cases: list[tuple[tuple[int, str, str], str]] = [
        ((2, "", "boom happened"), "discovery_failed"),
        ((0, "not-json", ""), "discovery_invalid_output"),
        ((0, "[]", ""), "discovery_invalid_output"),
        ((0, json.dumps({"devices": []}), ""), "discovery_invalid_output"),
        ((0, json.dumps(raw_snapshot(devices="oops")), ""), "discovery_invalid_output"),
        ((0, json.dumps(raw_snapshot(tencentMeeting=[])), ""), "discovery_invalid_output"),
    ]
    for response, code in cases:
        service = AudioDiscoveryService(["sidecar"], platform="win32", runner=FakeRunner([response]))
        result = await service.scan()
        assert result["supported"] is False, response
        assert result["discovery"]["error"]["code"] == code, response
        assert result["tencentMeeting"]["failureCode"] == code, response
        assert service.last_snapshot is None


async def test_missing_runner_binary_maps_to_unavailable() -> None:
    async def missing(command: list[str], timeout_seconds: float) -> tuple[int, str, str]:
        raise FileNotFoundError("sidecar.exe")

    service = AudioDiscoveryService(["missing"], platform="win32", runner=missing)
    result = await service.scan()

    assert result["discovery"]["error"]["code"] == "discovery_unavailable"
    assert "sidecar.exe" in result["discovery"]["error"]["message"]


async def test_oversized_output_is_rejected() -> None:
    service = AudioDiscoveryService(
        ["sidecar"],
        platform="win32",
        runner=FakeRunner([(0, "x" * 2_000_001, "")]),
    )
    result = await service.scan()
    assert result["discovery"]["error"]["code"] == "discovery_invalid_output"


async def test_failure_keeps_last_good_snapshot_marked_stale() -> None:
    runner = FakeRunner([ok(), (1, "", "transient failure")])
    service = AudioDiscoveryService(["sidecar"], platform="win32", runner=runner, ttl_seconds=0)

    good = await service.scan()
    assert good["discovery"]["stale"] is False
    failed = await service.scan(force=True)

    assert failed["supported"] is True
    assert failed["devices"][0]["deviceId"] == "dev-1"
    assert failed["discovery"]["stale"] is True
    assert failed["discovery"]["cached"] is True
    assert failed["discovery"]["error"]["code"] == "discovery_failed"
    assert any("transient failure" in item for item in failed["warnings"])
    # 失败不能污染缓存的上一次成功结果。
    assert service.last_snapshot["discovery"]["stale"] is False


async def test_snapshot_arrays_and_text_are_bounded() -> None:
    raw = raw_snapshot(
        devices=[{"deviceId": f"d{i}", "deviceName": "x" * 2000} for i in range(200)],
        applications=[{"sourceId": f"a{i}"} for i in range(MAX_APPLICATIONS + 50)],
        warnings=[f"w{i}" for i in range(MAX_WARNINGS + 10)],
        tencentMeeting={"state": "BOGUS", "processes": [{"processId": i} for i in range(100)]},
    )
    service = AudioDiscoveryService(["sidecar"], platform="win32", runner=FakeRunner([(0, json.dumps(raw), "")]))
    result = await service.scan()

    assert len(result["devices"]) == MAX_DEVICES
    assert len(result["devices"][0]["deviceName"]) == MAX_TEXT
    assert len(result["applications"]) == MAX_APPLICATIONS
    assert len(result["warnings"]) == MAX_WARNINGS
    assert result["tencentMeeting"]["state"] == "UNKNOWN"
    assert len(result["tencentMeeting"]["processes"]) == 64
    assert result["browser"]["detected"] is False
    assert "浏览器" in result["browser"]["note"]


async def test_timeout_error_is_visible() -> None:
    async def timeout(command: list[str], timeout_seconds: float) -> tuple[int, str, str]:
        raise DiscoveryError("discovery_timeout", "audio discovery sidecar timed out after 1.0s")

    service = AudioDiscoveryService(["sidecar"], platform="win32", runner=timeout)
    result = await service.scan()
    assert result["supported"] is False
    assert result["discovery"]["error"]["code"] == "discovery_timeout"
    assert "timed out" in result["discovery"]["error"]["message"]


async def test_unexpected_runner_exception_is_mapped_to_discovery_failed() -> None:
    async def broken(command: list[str], timeout_seconds: float) -> tuple[int, str, str]:
        raise RuntimeError("unexpected")

    service = AudioDiscoveryService(["sidecar"], platform="win32", runner=broken)
    result = await service.scan()
    assert result["supported"] is False
    assert result["discovery"]["error"]["code"] == "discovery_failed"
