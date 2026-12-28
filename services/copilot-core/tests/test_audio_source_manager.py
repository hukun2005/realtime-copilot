"""V2.2 音频来源管理：策略计划、手动校验、腾讯会议状态叠加与回退历史。"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from copilot_core.capture.source_manager import (
    BROWSER_LEVEL_NOTE,
    AudioSourceManager,
    SourcePlanError,
)


def snapshot(
    *,
    supported: bool = True,
    loopback_supported: bool = True,
    tencent: dict[str, Any] | None = None,
    applications: list[dict[str, Any]] | None = None,
    devices: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    base_tencent = {
        "state": "NOT_FOUND",
        "appFound": False,
        "sessionFound": False,
        "audioActive": False,
        "captureAvailable": False,
        "capturing": False,
        "dataReceived": False,
        "processLoopbackSupported": loopback_supported,
        "rootProcessId": None,
        "captureProcessId": None,
        "processes": [],
        "sessions": [],
    }
    if tencent:
        base_tencent.update(tencent)
    return {
        "supported": supported,
        "platform": "windows",
        "windowsBuild": 26300,
        "scannedAt": 1_700_000_000_000,
        "durationMs": 10,
        "processLoopback": {
            "supported": loopback_supported,
            "minimumBuild": 20348,
            "windowsBuild": 26300,
            "apiPresent": loopback_supported,
            "mode": "include_process_tree" if loopback_supported else "unavailable",
            "reason": None if loopback_supported else "windows_build_too_old",
        },
        "devices": devices
        if devices is not None
        else [
            {
                "deviceId": "speaker-a",
                "deviceName": "扬声器 A",
                "direction": "playback",
                "isDefault": True,
                "isAvailable": True,
            },
            {
                "deviceId": "speaker-off",
                "deviceName": "断开的设备",
                "direction": "playback",
                "isDefault": False,
                "isAvailable": False,
            },
        ],
        "applications": applications if applications is not None else [],
        "audioSessions": [],
        "tencentMeeting": base_tencent,
        "browser": {"detected": False, "sessions": [], "note": None},
        "warnings": [],
        "discovery": {"source": "sidecar", "cached": False, "stale": False, "durationMs": 10, "error": None},
    }


def tencent_active(**overrides: Any) -> dict[str, Any]:
    tencent = {
        "state": "AUDIO_ACTIVE",
        "appFound": True,
        "sessionFound": True,
        "audioActive": True,
        "captureAvailable": True,
        "rootProcessId": 4321,
        "captureProcessId": 4321,
        "processes": [{"processId": 4321, "processName": "WeMeetApp.exe"}],
        "sessions": [{"sessionId": "s1", "processId": 4321, "state": "active", "peakLevel": 0.4}],
    }
    tencent.update(overrides)
    return tencent


class FakeDiscovery:
    def __init__(self, data: dict[str, Any], *, last: dict[str, Any] | None = None) -> None:
        self.data = data
        self.calls = 0
        self.last_snapshot = copy.deepcopy(last)

    async def scan(self, *, force: bool = False) -> dict[str, Any]:
        self.calls += 1
        return copy.deepcopy(self.data)


def app_entry(**overrides: Any) -> dict[str, Any]:
    entry = {
        "sourceId": "app:500",
        "processId": 500,
        "processName": "notepad.exe",
        "displayName": "记事本",
        "isRunning": True,
        "hasAudioSession": True,
        "sessionState": "active",
        "isTencentMeeting": False,
        "isBrowser": False,
        "attribution": "application",
    }
    entry.update(overrides)
    return entry


async def test_auto_without_tencent_uses_system_loopback() -> None:
    discovery = FakeDiscovery(snapshot())
    manager = AudioSourceManager(discovery)

    plan = await manager.resolve_plan({})

    assert plan.policy == "auto"
    assert plan.mode == "loopback"
    assert plan.source_id == "device:default"
    assert plan.device_id is None
    assert plan.allow_fallback is True
    options = plan.sidecar_options({"mic": {"enabled": True}, "loopback": {"deviceId": None}})
    assert options["loopback"] == {"mode": "loopback"}
    assert options["mic"] == {"enabled": True}
    assert options["allowFallback"] is True


async def test_auto_uses_tencent_process_tree_when_session_active_and_supported() -> None:
    discovery = FakeDiscovery(snapshot(tencent=tencent_active()))
    manager = AudioSourceManager(discovery)

    plan = await manager.resolve_plan({})

    assert plan.mode == "process"
    assert plan.source_id == "tencent:4321"
    assert plan.source_type == "process_loopback"
    assert plan.capture_mode == "process_loopback"
    assert plan.process_id == 4321
    assert plan.process_name == "WeMeetApp.exe"
    assert plan.attribution == "tencent_meeting"
    options = plan.sidecar_options({"mic": {"enabled": False}})
    assert options["loopback"] == {"mode": "process", "processId": 4321, "includeProcessTree": True}
    assert options["allowFallback"] is True


async def test_auto_ignores_tencent_app_without_audio_session() -> None:
    discovery = FakeDiscovery(
        snapshot(tencent={"state": "APP_FOUND", "appFound": True, "rootProcessId": 4321, "processes": []})
    )
    manager = AudioSourceManager(discovery)

    plan = await manager.resolve_plan({})

    assert plan.mode == "loopback"
    assert plan.pre_fallback is None


async def test_auto_does_not_use_tencent_when_capture_unavailable_or_unsupported() -> None:
    for snap in (
        snapshot(tencent=tencent_active(captureAvailable=False)),
        snapshot(tencent=tencent_active(), loopback_supported=False),
    ):
        manager = AudioSourceManager(FakeDiscovery(snap))
        plan = await manager.resolve_plan({})
        assert plan.mode == "loopback"
        assert plan.pre_fallback is None


async def test_prefer_tencent_falls_back_with_reason_and_target_source() -> None:
    discovery = FakeDiscovery(snapshot(tencent={"state": "APP_FOUND", "appFound": True, "rootProcessId": 4321}))
    manager = AudioSourceManager(discovery)
    await manager.select({"policy": "prefer_tencent_meeting"}, snapshot=discovery.data)

    plan = await manager.resolve_plan({})

    assert plan.policy == "prefer_tencent_meeting"
    assert plan.mode == "loopback"
    assert plan.pre_fallback is not None
    assert plan.pre_fallback["used"] is True
    assert plan.pre_fallback["fromMode"] == "process"
    assert plan.pre_fallback["toMode"] == "loopback"
    assert plan.pre_fallback["code"] == "tencent_meeting_not_available"
    assert plan.pre_fallback["targetSourceId"] == "tencent:4321"
    assert "腾讯会议" in (plan.reason or "")
    options = plan.sidecar_options({})
    assert options["allowFallback"] is True
    assert options["loopback"] == {"mode": "loopback"}


async def test_prefer_tencent_without_fallback_raises_explicit_error() -> None:
    discovery = FakeDiscovery(snapshot())
    manager = AudioSourceManager(discovery)
    await manager.select({"policy": "prefer_tencent_meeting"}, snapshot=discovery.data)

    with pytest.raises(SourcePlanError) as exc_info:
        await manager.resolve_plan({"allowFallback": False})

    assert exc_info.value.code == "tencent_meeting_not_available"
    assert "腾讯会议" in exc_info.value.message


async def test_prefer_tencent_explains_unsupported_process_loopback() -> None:
    discovery = FakeDiscovery(snapshot(loopback_supported=False))
    manager = AudioSourceManager(discovery)
    await manager.select({"policy": "prefer_tencent_meeting"}, snapshot=discovery.data)

    plan = await manager.resolve_plan({})

    assert plan.mode == "loopback"
    assert "进程级采集" in (plan.reason or "")


async def test_manual_app_select_validates_and_resolves_process_plan() -> None:
    apps = [
        app_entry(),
        app_entry(
            sourceId="app:777",
            processId=777,
            rootProcessId=700,
            captureProcessId=700,
            processName="msedge.exe",
            displayName="Microsoft Edge",
            isBrowser=True,
            attribution="browser_level",
        ),
    ]
    discovery = FakeDiscovery(snapshot(applications=apps))
    manager = AudioSourceManager(discovery)

    with pytest.raises(SourcePlanError) as missing:
        await manager.select({"policy": "manual_app"}, snapshot=discovery.data)
    assert missing.value.code == "source_not_selected"

    with pytest.raises(SourcePlanError) as not_found:
        await manager.select({"policy": "manual_app", "sourceId": "app:404"}, snapshot=discovery.data)
    assert not_found.value.code == "source_not_found"

    selection = await manager.select({"policy": "manual_app", "sourceId": "app:500"}, snapshot=discovery.data)
    assert selection["manualSourceId"] == "app:500"
    assert selection["manualProcessId"] == 500
    assert selection["policy"] == "manual_app"

    plan = await manager.resolve_plan({})
    assert plan.mode == "process"
    assert plan.source_id == "app:500"
    assert plan.process_id == 500
    assert plan.process_name == "notepad.exe"
    assert plan.source_type == "process_loopback"
    assert plan.note is None

    await manager.select({"policy": "manual_app", "sourceId": "app:777"}, snapshot=discovery.data)
    browser_plan = await manager.resolve_plan({})
    assert browser_plan.source_type == "browser_level"
    assert browser_plan.capture_mode == "process_loopback"
    assert browser_plan.attribution == "browser_level"
    assert browser_plan.process_id == 700
    assert browser_plan.note == BROWSER_LEVEL_NOTE
    assert browser_plan.requested_metadata()["sourceType"] == "browser_level"


async def test_manual_app_falls_back_or_errors_when_app_gone_or_unsupported() -> None:
    apps = [app_entry()]
    discovery = FakeDiscovery(snapshot(applications=apps))
    manager = AudioSourceManager(discovery)
    await manager.select({"policy": "manual_app", "sourceId": "app:500"}, snapshot=discovery.data)

    discovery.data = snapshot(applications=[app_entry(isRunning=False)])
    fallback_plan = await manager.resolve_plan({})
    assert fallback_plan.mode == "loopback"
    assert fallback_plan.pre_fallback is not None
    assert fallback_plan.pre_fallback["code"] == "selected_source_not_found"
    assert fallback_plan.pre_fallback["targetSourceId"] == "app:500"

    with pytest.raises(SourcePlanError) as exc_info:
        await manager.resolve_plan({"allowFallback": False})
    assert exc_info.value.code == "selected_source_not_found"

    discovery.data = snapshot(applications=apps, loopback_supported=False)
    plan = await manager.resolve_plan({})
    assert plan.pre_fallback is not None
    assert plan.pre_fallback["code"] == "process_loopback_unsupported"
    with pytest.raises(SourcePlanError) as unsupported:
        await manager.resolve_plan({"allowFallback": False})
    assert unsupported.value.code == "process_loopback_unsupported"


async def test_manual_device_select_and_explicit_device_plan() -> None:
    discovery = FakeDiscovery(snapshot())
    manager = AudioSourceManager(discovery)

    with pytest.raises(SourcePlanError) as missing:
        await manager.select({"policy": "manual_device"}, snapshot=discovery.data)
    assert missing.value.code == "device_not_selected"

    with pytest.raises(SourcePlanError) as unavailable:
        await manager.select({"policy": "manual_device", "deviceId": "speaker-off"}, snapshot=discovery.data)
    assert unavailable.value.code == "device_not_found"

    # 录音设备或不存在 ID 也不能选作播放设备。
    with pytest.raises(SourcePlanError) as wrong_direction:
        await manager.select({"policy": "manual_device", "deviceId": "mic-1"}, snapshot=discovery.data)
    assert wrong_direction.value.code == "device_not_found"

    selection = await manager.select({"policy": "manual_device", "deviceId": "speaker-a"}, snapshot=discovery.data)
    assert selection["manualDeviceId"] == "speaker-a"

    plan = await manager.resolve_plan({})
    assert plan.mode == "loopback"
    assert plan.source_id == "device:speaker-a"
    assert plan.device_id == "speaker-a"
    assert plan.allow_fallback is False
    assert plan.sidecar_options({})["loopback"] == {"mode": "loopback", "deviceId": "speaker-a"}
    assert plan.sidecar_options({})["allowFallback"] is False


async def test_loopback_only_policy_ignores_tencent() -> None:
    discovery = FakeDiscovery(snapshot(tencent=tencent_active()))
    manager = AudioSourceManager(discovery)
    await manager.select({"policy": "loopback_only"}, snapshot=discovery.data)

    plan = await manager.resolve_plan({})

    assert plan.mode == "loopback"
    assert discovery.calls == 0  # loopback_only 不需要发现扫描
    assert plan.pre_fallback is None


async def test_invalid_policy_is_rejected() -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot()))
    with pytest.raises(SourcePlanError) as exc_info:
        await manager.select({"policy": "wild"}, snapshot=snapshot())
    assert exc_info.value.code == "invalid_policy"
    assert manager.policy == "auto"


async def test_explicit_payload_overrides_policy() -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot()))
    await manager.select({"policy": "manual_device", "deviceId": "speaker-a"}, snapshot=snapshot())

    explicit_device = await manager.resolve_plan({"loopback": {"deviceId": "speaker-b"}})
    assert explicit_device.device_id == "speaker-b"
    assert explicit_device.source_id == "device:speaker-b"
    assert explicit_device.note is not None

    explicit_process = await manager.resolve_plan({"loopback": {"mode": "process", "processId": 808}})
    assert explicit_process.mode == "process"
    assert explicit_process.process_id == 808
    assert explicit_process.source_id == "process:808"
    assert explicit_process.attribution == "application"
    assert explicit_process.sidecar_options({})["loopback"] == {
        "mode": "process",
        "processId": 808,
        "includeProcessTree": True,
    }

    with pytest.raises(SourcePlanError) as exc_info:
        await manager.resolve_plan({"loopback": {"mode": "process"}})
    assert exc_info.value.code == "process_not_found"


def capture_tencent(
    state: str = "capturing",
    *,
    mode: str = "process",
    frames: int = 0,
    data_received: bool = False,
    error: str | None = None,
    error_code: str | None = None,
    fallback: dict[str, Any] | None = None,
    generation: int = 1,
) -> dict[str, Any]:
    return {
        "state": state,
        "since": 1,
        "generation": generation,
        "mode": mode,
        "deviceId": None,
        "error": error,
        "errorCode": error_code,
        "captureSource": {
            "sourceId": "tencent:4321",
            "sourceType": "process_loopback",
            "captureMode": "process_loopback",
            "processId": 4321,
            "processName": "WeMeetApp.exe",
            "timestamp": 1,
            "status": "capturing",
        },
        "requestedSource": {
            "sourceId": "tencent:4321",
            "sourceType": "process_loopback",
            "captureMode": "process_loopback",
            "processId": 4321,
            "processName": "WeMeetApp.exe",
            "timestamp": 1,
            "status": "starting",
        },
        "fallback": fallback,
        "framesReceived": frames,
        "dataReceived": data_received,
        "lastFrameAtMs": 123 if data_received else None,
    }


def test_decorate_reports_tencent_capturing_then_data_received_and_failed() -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot(tencent=tencent_active())))
    base = snapshot(tencent=tencent_active())

    capturing = manager.decorate(base, capture_tencent(frames=0), {"frames": 5, "lastPeakDbfs": -20})
    assert capturing["tencentMeeting"]["state"] == "CAPTURING"
    assert capturing["tencentMeeting"]["capturing"] is True
    assert capturing["tencentMeeting"]["dataReceived"] is False
    assert capturing["capture"]["framesReceived"] == 0
    assert capturing["audio"]["lastPeakDbfs"] == -20
    assert capturing["selection"]["requiresRestart"] is True

    received = manager.decorate(base, capture_tencent(frames=3, data_received=True), {})
    assert received["tencentMeeting"]["state"] == "DATA_RECEIVED"
    assert received["tencentMeeting"]["dataReceived"] is True
    assert received["tencentMeeting"]["capturing"] is True
    assert received["capture"]["dataReceived"] is True

    failed = manager.decorate(
        base,
        capture_tencent(state="error", error="设备不可用", error_code="process_loopback_failed"),
        {},
    )
    assert failed["tencentMeeting"]["state"] == "FAILED"
    assert failed["tencentMeeting"]["failureCode"] == "process_loopback_failed"
    assert failed["tencentMeeting"]["failureReason"] == "设备不可用"
    assert failed["tencentMeeting"]["capturing"] is False
    # 原始发现快照不能被装饰过程修改。
    assert base["tencentMeeting"]["state"] == "AUDIO_ACTIVE"


def test_decorate_marks_tencent_failed_when_fallback_from_process_to_loopback() -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot(tencent=tencent_active())))
    fallback = {
        "used": True,
        "fromMode": "process",
        "toMode": "loopback",
        "reason": "目标进程退出",
        "code": "process_exited",
        "targetSourceId": "tencent:4321",
    }
    capture = capture_tencent(
        mode="loopback",
        frames=2,
        data_received=True,
        fallback=fallback,
        generation=2,
    )
    capture["captureSource"] = {
        "sourceId": "device:default",
        "sourceType": "system_loopback",
        "captureMode": "system_loopback",
        "timestamp": 1,
        "status": "capturing",
    }
    decorated = manager.decorate(snapshot(tencent=tencent_active()), capture, {})

    assert decorated["tencentMeeting"]["state"] == "FAILED"
    assert decorated["tencentMeeting"]["failureCode"] == "process_exited"
    assert decorated["tencentMeeting"]["failureReason"] == "目标进程退出"
    assert decorated["lastFallback"] == decorated["fallbackHistory"][-1]
    assert decorated["lastFallback"]["generation"] == 2


def test_decorate_marks_prefer_tencent_policy_resolution_error_as_failed() -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot()))
    manager._policy = "prefer_tencent_meeting"
    capture = {
        "state": "error",
        "generation": 1,
        "mode": "loopback",
        "error": "未发现正在运行的腾讯会议桌面客户端",
        "errorCode": "tencent_meeting_not_available",
        "captureSource": {
            "sourceId": "device:default",
            "sourceType": "system_loopback",
            "captureMode": "system_loopback",
            "timestamp": 1,
            "status": "error",
        },
        "framesReceived": 0,
        "dataReceived": False,
    }
    decorated = manager.decorate(snapshot(), capture, {})
    assert decorated["tencentMeeting"]["state"] == "FAILED"
    assert decorated["tencentMeeting"]["failureCode"] == "tencent_meeting_not_available"


def test_browser_capture_is_not_reported_as_tencent_process_capture() -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot(tencent=tencent_active())))
    capture = {
        "state": "capturing",
        "generation": 1,
        "mode": "process",
        "captureSource": {
            "sourceId": "app:777",
            "sourceType": "browser_level",
            "captureMode": "process_loopback",
            "processId": 777,
            "processName": "msedge.exe",
            "timestamp": 1,
            "status": "capturing",
        },
        "requestedSource": None,
        "framesReceived": 5,
        "dataReceived": True,
    }
    decorated = manager.decorate(snapshot(tencent=tencent_active()), capture, {})
    # 浏览器进程不是腾讯会议的 captureProcessId，不能把浏览器采集标成腾讯会议采集。
    assert decorated["tencentMeeting"]["capturing"] is False
    assert decorated["tencentMeeting"]["dataReceived"] is False
    assert decorated["tencentMeeting"]["state"] == "AUDIO_ACTIVE"


def test_fallback_history_is_deduplicated_and_bounded() -> None:
    manager = AudioSourceManager(FakeDiscovery(snapshot()))
    for generation in range(1, 26):
        fallback = {
            "used": True,
            "fromMode": "process",
            "toMode": "loopback",
            "reason": "failed",
            "code": "process_failed",
            "targetSourceId": "tencent:4321",
        }
        capture = capture_tencent(state="capturing", mode="loopback", fallback=fallback, generation=generation)
        manager.decorate(snapshot(), capture, {})
        # 同一 generation + code + fromMode + target 重复上报只记录一次。
        manager.decorate(snapshot(), capture, {})

    assert len(manager._fallback_history) == 20
    generations = [item["generation"] for item in manager._fallback_history]
    assert generations == list(range(6, 26))
    assert all(item["used"] for item in manager._fallback_history)


def test_status_does_not_trigger_scan_and_handles_unknown() -> None:
    discovery = FakeDiscovery(snapshot(), last=None)
    manager = AudioSourceManager(discovery)

    unknown = manager.status({"state": "idle"}, {"frames": 0})
    assert discovery.calls == 0
    assert unknown["discovery"]["source"] == "none"
    assert unknown["tencentMeeting"]["state"] == "UNKNOWN"
    assert unknown["tencentMeeting"]["failureCode"] == "not_scanned"
    assert unknown["selection"]["policy"] == "auto"
    assert unknown["fallbackHistory"] == []

    discovery.last_snapshot = snapshot()
    cached = manager.status({"state": "idle"}, {})
    assert discovery.calls == 0
    assert cached["devices"][0]["deviceId"] == "speaker-a"
