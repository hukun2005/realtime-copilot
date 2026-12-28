"""V2.2 采集控制面与来源管理集成：计划下发、元数据、错误/回退、restart 与去重。"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pytest
from capture_harness import REQUEST_ID, FakeConnection, Harness
from copilot_core.capture import CaptureState
from copilot_core.capture.source_manager import AudioSourceManager

from copilot_protocol import make_event


def snapshot(tencent: dict[str, Any] | None = None, *, supported: bool = True) -> dict[str, Any]:
    base_tencent = {
        "state": "NOT_FOUND",
        "appFound": False,
        "sessionFound": False,
        "audioActive": False,
        "captureAvailable": False,
        "processLoopbackSupported": supported,
        "rootProcessId": None,
        "captureProcessId": None,
        "processes": [],
        "sessions": [],
    }
    if tencent:
        base_tencent.update(tencent)
    return {
        "supported": True,
        "platform": "windows",
        "windowsBuild": 26300,
        "scannedAt": 1_700_000_000_000,
        "durationMs": 5,
        "processLoopback": {
            "supported": supported,
            "minimumBuild": 20348,
            "windowsBuild": 26300,
            "apiPresent": supported,
            "mode": "include_process_tree" if supported else "unavailable",
            "reason": None,
        },
        "devices": [
            {
                "deviceId": "speaker-a",
                "deviceName": "扬声器 A",
                "direction": "playback",
                "isDefault": True,
                "isAvailable": True,
            }
        ],
        "applications": [],
        "audioSessions": [],
        "tencentMeeting": base_tencent,
        "browser": {"detected": False, "sessions": [], "note": None},
        "warnings": [],
        "discovery": {"source": "sidecar", "cached": False, "stale": False, "durationMs": 5, "error": None},
    }


def tencent_active() -> dict[str, Any]:
    return {
        "state": "AUDIO_ACTIVE",
        "appFound": True,
        "sessionFound": True,
        "audioActive": True,
        "captureAvailable": True,
        "rootProcessId": 4321,
        "captureProcessId": 4321,
        "processes": [{"processId": 4321, "processName": "WeMeetApp.exe"}],
        "sessions": [{"sessionId": "s1", "processId": 4321, "state": "active", "peakLevel": 0.2}],
    }


class FakeDiscovery:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.calls = 0
        self.last_snapshot = copy.deepcopy(data)

    async def scan(self, *, force: bool = False) -> dict[str, Any]:
        self.calls += 1
        self.last_snapshot = copy.deepcopy(self.data)
        return copy.deepcopy(self.data)


def tencent_source() -> dict[str, Any]:
    return {
        "sourceId": "tencent:4321",
        "sourceType": "process_loopback",
        "captureMode": "process_loopback",
        "processId": 4321,
        "processName": "WeMeetApp.exe",
        "timestamp": 1,
        "status": "capturing",
    }


async def test_start_passes_manager_plan_to_sidecar_and_tracks_data(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = FakeDiscovery(snapshot(tencent_active()))
    manager = AudioSourceManager(discovery)
    audio = {"frames": 0, "lastFrameAtMs": None}
    harness = Harness(monkeypatch, source_manager=manager, audio_stats=lambda: dict(audio))
    connection = FakeConnection()

    await harness.controller.start(harness.start_event())
    assert harness.controller.state is CaptureState.STARTING
    snapshot_state = harness.controller.snapshot()
    assert snapshot_state["mode"] == "process"
    assert snapshot_state["requestedSource"]["sourceId"] == "tencent:4321"
    assert snapshot_state["captureSource"]["sourceId"] == "tencent:4321"
    assert snapshot_state["dataReceived"] is False
    assert snapshot_state["framesReceived"] == 0

    await harness.controller.attach(connection)
    await asyncio.sleep(0)
    control_type, options, _ = connection.control[0]
    assert control_type == "capture.start"
    assert options["loopback"] == {"mode": "process", "processId": 4321, "includeProcessTree": True}
    assert options["allowFallback"] is True

    await harness.controller.handle_status(
        harness.status("capturing", mode="process", captureSource=tencent_source())
    )
    assert harness.controller.state is CaptureState.CAPTURING
    assert harness.controller.snapshot()["captureSource"]["processName"] == "WeMeetApp.exe"
    assert harness.last_state() == "capturing"

    audio["frames"] = 7
    audio["lastFrameAtMs"] = 1_700_000_000_123
    state = harness.controller.snapshot()
    assert state["framesReceived"] == 7
    assert state["dataReceived"] is True
    assert state["lastFrameAtMs"] == 1_700_000_000_123
    decorated = manager.status(harness.controller.snapshot(), {"frames": 7})
    assert decorated["tencentMeeting"]["state"] == "DATA_RECEIVED"
    assert decorated["tencentMeeting"]["dataReceived"] is True
    assert decorated["capture"]["dataReceived"] is True


async def test_plan_error_emits_status_error_without_spawning(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = FakeDiscovery(snapshot())
    manager = AudioSourceManager(discovery)
    await manager.select({"policy": "prefer_tencent_meeting"}, snapshot=discovery.data)
    harness = Harness(monkeypatch, source_manager=manager)
    event = make_event(
        "capture.start",
        {"loopback": {"deviceId": None, "processId": None}, "mic": {"enabled": True}, "allowFallback": False},
        REQUEST_ID,
    )

    await harness.controller.start(event)

    assert harness.controller.state is CaptureState.ERROR
    assert not harness.spawned
    state = harness.controller.snapshot()
    assert state["errorCode"] == "tencent_meeting_not_available"
    assert state["captureSource"]["sourceId"] == "device:default"
    assert state["captureSource"]["status"] == "error"
    assert [item.type for item in harness.events] == ["audio.status"]
    error_event = harness.events[-1].payload
    assert error_event.state == "error"
    assert error_event.error_code == "tencent_meeting_not_available"
    assert error_event.capture_source is not None
    decorated = manager.status(state, {})
    assert decorated["tencentMeeting"]["state"] == "FAILED"
    assert decorated["tencentMeeting"]["failureCode"] == "tencent_meeting_not_available"


async def test_restart_stops_old_session_then_starts_new_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = FakeDiscovery(snapshot())
    manager = AudioSourceManager(discovery)
    harness = Harness(monkeypatch, source_manager=manager)
    first = FakeConnection()
    second = FakeConnection()

    await harness.controller.start(harness.start_event())
    await harness.controller.attach(first)
    await asyncio.sleep(0)
    await harness.controller.handle_status(harness.status("capturing", mode="loopback"))
    assert first.control[0][1]["loopback"] == {"mode": "loopback"}
    assert harness.controller.generation == 1

    # 切换策略后显式 restart：先等旧会话 stop 完成，再按新策略启动。
    discovery.data = snapshot(tencent_active())
    restart_task = asyncio.create_task(harness.controller.restart(harness.start_event()))
    await asyncio.sleep(0.02)
    assert harness.controller.state is CaptureState.STOPPING
    assert first.control[-1][0] == "capture.stop"

    await harness.controller.handle_status(harness.status("idle"), first)
    await restart_task
    assert harness.controller.state is CaptureState.STARTING
    assert len(harness.spawned) == 2
    assert harness.controller.generation == 2
    assert harness.controller.snapshot()["mode"] == "process"

    await harness.controller.attach(second)
    await asyncio.sleep(0)
    assert second.control[0][1]["loopback"] == {"mode": "process", "processId": 4321, "includeProcessTree": True}


async def test_status_error_preserves_source_metadata_for_tencent(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = FakeDiscovery(snapshot(tencent_active()))
    manager = AudioSourceManager(discovery)
    harness = Harness(monkeypatch, source_manager=manager)
    connection = FakeConnection()

    await harness.controller.start(harness.start_event())
    await harness.controller.attach(connection)
    await asyncio.sleep(0)
    await harness.controller.handle_status(
        harness.status("capturing", mode="process", captureSource=tencent_source())
    )

    await harness.controller.handle_status(
        harness.status(
            "error",
            mode="process",
            error="目标进程已退出",
            errorCode="process_exited",
            captureSource={**tencent_source(), "status": "error"},
        )
    )

    assert harness.controller.state is CaptureState.ERROR
    state = harness.controller.snapshot()
    assert state["errorCode"] == "process_exited"
    assert state["captureSource"]["sourceId"] == "tencent:4321"
    assert state["requestedSource"]["sourceId"] == "tencent:4321"
    assert harness.events[-1].type == "audio.status"
    assert harness.events[-1].payload.capture_source.source_id == "tencent:4321"
    assert harness.spawned[0].returncode is not None
    decorated = manager.status(state, {})
    assert decorated["tencentMeeting"]["state"] == "FAILED"
    assert decorated["tencentMeeting"]["failureReason"] == "目标进程已退出"


async def test_capturing_fallback_update_emits_status_and_records_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = FakeDiscovery(snapshot(tencent_active()))
    manager = AudioSourceManager(discovery)
    audio = {"frames": 0}
    harness = Harness(monkeypatch, source_manager=manager, audio_stats=lambda: dict(audio))
    connection = FakeConnection()
    await harness.controller.start(harness.start_event())
    await harness.controller.attach(connection)
    await asyncio.sleep(0)
    await harness.controller.handle_status(
        harness.status("capturing", mode="process", captureSource=tencent_source())
    )
    audio["frames"] = 80
    assert harness.controller.snapshot()["framesReceived"] == 80
    assert harness.controller.snapshot()["dataReceived"] is True
    audio["frames"] = 100
    events_before = len(harness.events)

    fallback = {
        "used": True,
        "fromMode": "process",
        "toMode": "loopback",
        "reason": "目标进程退出，已切换系统回环",
        "code": "process_exited",
    }
    await harness.controller.handle_status(
        harness.status(
            "capturing",
            mode="loopback",
            deviceId="speaker-a",
            captureSource={
                "sourceId": "device:speaker-a",
                "sourceType": "system_loopback",
                "captureMode": "system_loopback",
                "deviceId": "speaker-a",
                "deviceName": "扬声器 A",
                "timestamp": 2,
                "status": "capturing",
            },
            fallback=fallback,
        )
    )

    assert harness.controller.state is CaptureState.CAPTURING
    assert len(harness.events) == events_before + 1
    event = harness.events[-1]
    assert event.type == "audio.status"
    assert event.payload.state == "capturing"
    assert event.payload.mode == "loopback"
    assert event.payload.fallback.used is True
    # Core 补全 targetSourceId，UI 据此标记腾讯会议采集失败并已回退。
    assert event.payload.fallback.target_source_id == "tencent:4321"
    state = harness.controller.snapshot()
    assert state["mode"] == "loopback"
    assert state["deviceId"] == "speaker-a"
    assert state["captureSource"]["sourceId"] == "device:speaker-a"
    assert state["fallback"]["code"] == "process_exited"
    assert state["fallback"]["targetSourceId"] == "tencent:4321"
    # 回退后重置帧基线：回退前的帧不能冒充新回环已收到有效音频。
    assert state["framesReceived"] == 0
    assert state["dataReceived"] is False
    audio["frames"] = 115
    state_after_frames = harness.controller.snapshot()
    assert state_after_frames["framesReceived"] == 15
    assert state_after_frames["dataReceived"] is True

    decorated = manager.status(state, {})
    assert decorated["tencentMeeting"]["state"] == "FAILED"
    assert decorated["tencentMeeting"]["failureCode"] == "process_exited"
    assert len(decorated["fallbackHistory"]) == 1
    # 同一回退重复上报不会重复记录历史。
    await harness.controller.handle_status(
        harness.status(
            "capturing",
            mode="loopback",
            deviceId="speaker-a",
            captureSource=state["captureSource"],
            fallback=fallback,
        )
    )
    decorated_again = manager.status(harness.controller.snapshot(), {})
    assert len(decorated_again["fallbackHistory"]) == 1


async def test_concurrent_start_calls_spawn_only_one_sidecar(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot()))
    harness = Harness(monkeypatch, source_manager=manager)

    await asyncio.gather(
        harness.controller.start(harness.start_event()),
        harness.controller.start(harness.start_event()),
    )

    assert len(harness.spawned) == 1
    assert harness.controller.state is CaptureState.STARTING


async def test_rapid_restart_while_starting_cleans_up_previous_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot()))
    harness = Harness(monkeypatch, source_manager=manager)

    await harness.controller.start(harness.start_event())
    assert len(harness.spawned) == 1
    # STARTING 阶段尚未建立音频连接：restart 必须直接终止旧 sidecar 再启动新的。
    await harness.controller.restart(harness.start_event())

    assert len(harness.spawned) == 2
    assert harness.spawned[0].returncode is not None
    assert harness.controller.state is CaptureState.STARTING
    assert harness.controller.generation == 2
    assert harness.controller.snapshot()["sidecarPid"] == harness.spawned[1].pid
