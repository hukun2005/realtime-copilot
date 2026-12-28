"""统一音频来源管理：策略选择、采集计划、回退记录与腾讯会议状态叠加。

策略：
- auto：腾讯会议有可用音频会话且系统支持进程级采集时优先进程级，否则系统回环；
- loopback_only：始终系统回环；
- prefer_tencent_meeting：优先腾讯会议独立音频，不可用时按 allowFallback 回退系统回环；
- manual_app：进程级采集指定应用；不可用/不支持时按 allowFallback 回退或报错；
- manual_device：系统回环采集指定播放设备（不静默切换设备）。

选择策略不会自动重启正在进行的采集（不未经授权改变采集范围）；切换需要调用 capture switch 或显式 stop/start。
"""

from __future__ import annotations

import copy
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..audio.discovery import AudioDiscoveryService

POLICY_AUTO = "auto"
POLICY_LOOPBACK_ONLY = "loopback_only"
POLICY_PREFER_TENCENT = "prefer_tencent_meeting"
POLICY_MANUAL_APP = "manual_app"
POLICY_MANUAL_DEVICE = "manual_device"
POLICIES = (
    POLICY_AUTO,
    POLICY_LOOPBACK_ONLY,
    POLICY_PREFER_TENCENT,
    POLICY_MANUAL_APP,
    POLICY_MANUAL_DEVICE,
)

BROWSER_LEVEL_NOTE = "当前选择的是浏览器进程：只能采集整个浏览器的输出（浏览器级），无法隔离腾讯会议标签页，不能当作腾讯会议独立音频。"


class SourcePlanError(Exception):
    """无法按当前策略得到可执行采集计划。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CapturePlan:
    """一次 capture.start 的解析结果（只含可序列化字段）。"""

    policy: str
    mode: str  # loopback | process
    source_id: str
    source_type: str  # system_loopback | process_loopback | browser_level
    capture_mode: str  # system_loopback | process_loopback
    device_id: str | None = None
    process_id: int | None = None
    process_name: str | None = None
    attribution: str = "system"  # system | tencent_meeting | browser_level | application
    allow_fallback: bool = True
    pre_fallback: dict[str, Any] | None = None
    reason: str | None = None
    note: str | None = None

    def requested_metadata(self, status: str = "starting") -> dict[str, Any]:
        """构造请求来源元数据（用于 captureSource / requestedSource）。"""
        timestamp = int(time.time() * 1000)
        return {
            "sourceId": self.source_id,
            "sourceType": self.source_type,
            "captureMode": self.capture_mode,
            "processId": self.process_id,
            "processName": self.process_name,
            "deviceId": None if self.mode == "process" else self.device_id,
            "deviceName": None,
            "timestamp": timestamp,
            "status": status,
        }

    def sidecar_options(self, base_payload: dict[str, Any]) -> dict[str, Any]:
        """把计划覆盖进原始 capture.start payload，保留 mic 等既有选项。"""
        options = copy.deepcopy(base_payload)
        if self.mode == "process":
            options["loopback"] = {
                "mode": "process",
                "processId": self.process_id,
                "includeProcessTree": True,
            }
        else:
            loopback: dict[str, Any] = {"mode": "loopback"}
            if self.device_id:
                loopback["deviceId"] = self.device_id
            options["loopback"] = loopback
        options["allowFallback"] = bool(self.allow_fallback)
        return options

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "mode": self.mode,
            "sourceId": self.source_id,
            "sourceType": self.source_type,
            "captureMode": self.capture_mode,
            "deviceId": self.device_id,
            "processId": self.process_id,
            "processName": self.process_name,
            "attribution": self.attribution,
            "allowFallback": self.allow_fallback,
            "preFallback": self.pre_fallback,
            "reason": self.reason,
            "note": self.note,
        }


def _allow_fallback(payload: dict[str, Any]) -> bool:
    value = payload.get("allowFallback")
    return value if isinstance(value, bool) else True


def _loopback_plan(
    policy: str,
    *,
    device_id: str | None = None,
    allow_fallback: bool = True,
    pre_fallback: dict[str, Any] | None = None,
    reason: str | None = None,
    note: str | None = None,
) -> CapturePlan:
    source_id = f"device:{device_id}" if device_id else "device:default"
    return CapturePlan(
        policy=policy,
        mode="loopback",
        source_id=source_id,
        source_type="system_loopback",
        capture_mode="system_loopback",
        device_id=device_id,
        allow_fallback=allow_fallback,
        pre_fallback=pre_fallback,
        reason=reason,
        note=note,
    )


def _process_plan(
    policy: str,
    *,
    process_id: int,
    process_name: str | None,
    source_id: str,
    attribution: str,
    allow_fallback: bool = True,
    note: str | None = None,
) -> CapturePlan:
    source_type = "browser_level" if attribution == "browser_level" else "process_loopback"
    return CapturePlan(
        policy=policy,
        mode="process",
        source_id=source_id,
        source_type=source_type,
        capture_mode="process_loopback",
        process_id=process_id,
        process_name=process_name,
        attribution=attribution,
        allow_fallback=allow_fallback,
        note=note,
    )


class AudioSourceManager:
    """音频来源管理状态（策略、选择、计划解析、发现结果装饰）。"""

    def __init__(self, discovery: AudioDiscoveryService, *, logger: Any | None = None) -> None:
        self._discovery = discovery
        self._logger = logger
        self._policy = POLICY_AUTO
        self._manual_source_id: str | None = None
        self._manual_process_id: int | None = None
        self._manual_device_id: str | None = None
        self._last_plan: CapturePlan | None = None
        self._fallback_history: deque[dict[str, Any]] = deque(maxlen=20)
        self._last_fallback_key: tuple[Any, ...] | None = None

    @property
    def policy(self) -> str:
        return self._policy

    @property
    def last_plan(self) -> CapturePlan | None:
        return self._last_plan

    def selection(self, *, capturing: bool = False) -> dict[str, Any]:
        return {
            "policy": self._policy,
            "manualSourceId": self._manual_source_id,
            "manualProcessId": self._manual_process_id,
            "manualDeviceId": self._manual_device_id,
            "requiresRestart": bool(capturing),
        }

    # ------------------------------------------------------------------ 策略选择

    async def select(
        self,
        payload: dict[str, Any],
        *,
        snapshot: dict[str, Any] | None = None,
        capturing: bool = False,
    ) -> dict[str, Any]:
        """更新用户策略/手动来源；校验手动来源存在，不自动重启采集。"""
        policy = payload.get("policy") if isinstance(payload.get("policy"), str) else self._policy
        if policy not in POLICIES:
            raise SourcePlanError("invalid_policy", f"unsupported audio source policy: {policy}")

        if policy == POLICY_MANUAL_APP:
            source_id = _str_or_none(payload.get("sourceId"))
            process_id = _positive_int_or_none(payload.get("processId"))
            if source_id is None and process_id is None:
                source_id = self._manual_source_id
                process_id = self._manual_process_id
            if source_id is None and process_id is None:
                raise SourcePlanError("source_not_selected", "manual_app policy requires sourceId or processId")
            snapshot = snapshot if snapshot is not None else await self._discovery.scan()
            app = _find_application(snapshot, source_id=source_id, process_id=process_id)
            if app is None or not bool(app.get("isRunning", True)):
                raise SourcePlanError("source_not_found", "所选应用当前不可用或不在运行")
            self._manual_source_id = _str_or_none(app.get("sourceId"))
            self._manual_process_id = _positive_int_or_none(app.get("processId"))
        elif policy == POLICY_MANUAL_DEVICE:
            device_id = _str_or_none(payload.get("deviceId")) or self._manual_device_id
            if device_id is None:
                raise SourcePlanError("device_not_selected", "manual_device policy requires deviceId")
            snapshot = snapshot if snapshot is not None else await self._discovery.scan()
            device = _find_device(snapshot, device_id)
            if device is None or not bool(device.get("isAvailable", False)):
                raise SourcePlanError("device_not_found", "所选播放设备当前不可用")
            self._manual_device_id = device_id
        else:
            # 切换回自动/仅回环/优先腾讯会议时保留手动项作为下次切换的候选，不影响当前策略。
            pass

        self._policy = policy
        return self.selection(capturing=capturing)

    # ------------------------------------------------------------------ 计划解析

    async def resolve_plan(self, payload: dict[str, Any]) -> CapturePlan:
        """按显式请求覆盖或当前策略生成采集计划；可能触发缓存/一次发现扫描。"""
        allow_fallback = _allow_fallback(payload)
        explicit = self._explicit_plan(payload, allow_fallback)
        if explicit is not None:
            self._last_plan = explicit
            return explicit

        policy = self._policy
        plan: CapturePlan
        if policy == POLICY_LOOPBACK_ONLY:
            plan = _loopback_plan(policy, allow_fallback=allow_fallback)
        elif policy == POLICY_MANUAL_DEVICE:
            if not self._manual_device_id:
                raise SourcePlanError("device_not_selected", "manual_device policy requires a playback device")
            plan = _loopback_plan(
                policy,
                device_id=self._manual_device_id,
                allow_fallback=False,
                note="手动指定播放设备：设备不可用时会明确失败，不会静默切换到默认设备。",
            )
        elif policy == POLICY_AUTO:
            snapshot = await self._discovery.scan()
            tencent_plan = self._tencent_plan(snapshot, policy, allow_fallback)
            if tencent_plan is not None:
                plan = tencent_plan
            else:
                plan = _loopback_plan(
                    policy,
                    allow_fallback=allow_fallback,
                    reason=self._tencent_unavailable_reason(snapshot),
                )
        elif policy == POLICY_PREFER_TENCENT:
            snapshot = await self._discovery.scan()
            tencent_plan = self._tencent_plan(snapshot, policy, allow_fallback)
            if tencent_plan is not None:
                plan = tencent_plan
            else:
                reason = self._tencent_unavailable_reason(snapshot)
                if not allow_fallback:
                    raise SourcePlanError("tencent_meeting_not_available", reason)
                tencent = snapshot.get("tencentMeeting") if isinstance(snapshot.get("tencentMeeting"), dict) else {}
                target_source = self._tencent_source_id(tencent)
                fallback = {
                    "used": True,
                    "fromMode": "process",
                    "toMode": "loopback",
                    "reason": reason,
                    "code": "tencent_meeting_not_available",
                }
                if target_source:
                    fallback["targetSourceId"] = target_source
                plan = _loopback_plan(
                    policy,
                    allow_fallback=allow_fallback,
                    pre_fallback=fallback,
                    reason=reason,
                )
        elif policy == POLICY_MANUAL_APP:
            snapshot = await self._discovery.scan()
            plan = self._manual_app_plan(snapshot, allow_fallback)
        else:  # pragma: no cover - select() 已验证策略
            raise SourcePlanError("invalid_policy", f"unsupported audio source policy: {policy}")

        self._last_plan = plan
        return plan

    def _explicit_plan(self, payload: dict[str, Any], allow_fallback: bool) -> CapturePlan | None:
        loopback = payload.get("loopback") if isinstance(payload.get("loopback"), dict) else {}
        device_id = _str_or_none(loopback.get("deviceId"))
        if device_id:
            return _loopback_plan(
                self._policy,
                device_id=device_id,
                allow_fallback=allow_fallback,
                note="请求显式指定了播放设备。",
            )
        process_id = _positive_int_or_none(loopback.get("processId"))
        mode = loopback.get("mode")
        if process_id is not None or mode == "process":
            if process_id is None:
                raise SourcePlanError("process_not_found", "process capture requires a valid process id")
            return _process_plan(
                self._policy,
                process_id=process_id,
                process_name=None,
                source_id=f"process:{process_id}",
                attribution="application",
                allow_fallback=allow_fallback,
                note="请求显式指定了目标进程。",
            )
        return None

    def _tencent_plan(
        self,
        snapshot: dict[str, Any],
        policy: str,
        allow_fallback: bool,
    ) -> CapturePlan | None:
        tencent = snapshot.get("tencentMeeting") if isinstance(snapshot.get("tencentMeeting"), dict) else {}
        support = snapshot.get("processLoopback") if isinstance(snapshot.get("processLoopback"), dict) else {}
        if not bool(support.get("supported", False)):
            return None
        if not bool(tencent.get("appFound", False)):
            return None
        if not (bool(tencent.get("sessionFound", False)) or bool(tencent.get("audioActive", False))):
            return None
        if not bool(tencent.get("captureAvailable", True)):
            return None
        root_pid = _positive_int_or_none(tencent.get("captureProcessId")) or _positive_int_or_none(
            tencent.get("rootProcessId")
        )
        if root_pid is None:
            return None
        process_name = None
        for item in tencent.get("processes") or []:
            if isinstance(item, dict) and _positive_int_or_none(item.get("processId")) == root_pid:
                process_name = _str_or_none(item.get("processName"))
                break
        return _process_plan(
            policy,
            process_id=root_pid,
            process_name=process_name,
            source_id=f"tencent:{root_pid}",
            attribution="tencent_meeting",
            allow_fallback=allow_fallback,
        )

    def _manual_app_plan(self, snapshot: dict[str, Any], allow_fallback: bool) -> CapturePlan:
        app = _find_application(
            snapshot,
            source_id=self._manual_source_id,
            process_id=self._manual_process_id,
        )
        target_source = self._manual_source_id or (
            f"process:{self._manual_process_id}" if self._manual_process_id else None
        )
        if app is None or not bool(app.get("isRunning", True)):
            reason = "所选应用当前不可用或已退出"
            return self._manual_fallback_or_error(
                "selected_source_not_found", reason, allow_fallback, target_source
            )

        support = snapshot.get("processLoopback") if isinstance(snapshot.get("processLoopback"), dict) else {}
        if not bool(support.get("supported", False)):
            reason = "当前 Windows 版本或音频组件不支持进程级采集"
            return self._manual_fallback_or_error(
                "process_loopback_unsupported", reason, allow_fallback, target_source
            )

        process_id = (
            _positive_int_or_none(app.get("captureProcessId"))
            or _positive_int_or_none(app.get("rootProcessId"))
            or _positive_int_or_none(app.get("processId"))
        )
        if process_id is None:
            return self._manual_fallback_or_error(
                "process_not_found", "所选应用没有可用的进程 ID", allow_fallback, target_source
            )
        attribution = _str_or_none(app.get("attribution")) or "application"
        if bool(app.get("isTencentMeeting", False)):
            attribution = "tencent_meeting"
        elif bool(app.get("isBrowser", False)):
            attribution = "browser_level"
        source_id = _str_or_none(app.get("sourceId")) or f"process:{process_id}"
        return _process_plan(
            self._policy,
            process_id=process_id,
            process_name=_str_or_none(app.get("processName")),
            source_id=source_id,
            attribution=attribution,
            allow_fallback=allow_fallback,
            note=BROWSER_LEVEL_NOTE if attribution == "browser_level" else None,
        )

    def _manual_fallback_or_error(
        self,
        code: str,
        reason: str,
        allow_fallback: bool,
        target_source: str | None,
    ) -> CapturePlan:
        if not allow_fallback:
            raise SourcePlanError(code, reason)
        fallback: dict[str, Any] = {
            "used": True,
            "fromMode": "process",
            "toMode": "loopback",
            "reason": reason,
            "code": code,
        }
        if target_source:
            fallback["targetSourceId"] = target_source
        return _loopback_plan(
            self._policy,
            allow_fallback=allow_fallback,
            pre_fallback=fallback,
            reason=reason,
        )

    def _tencent_unavailable_reason(self, snapshot: dict[str, Any]) -> str:
        tencent = snapshot.get("tencentMeeting") if isinstance(snapshot.get("tencentMeeting"), dict) else {}
        support = snapshot.get("processLoopback") if isinstance(snapshot.get("processLoopback"), dict) else {}
        if not bool(snapshot.get("supported", False)):
            error = (snapshot.get("discovery") or {}).get("error") or {}
            return str(error.get("message") or "音频来源发现不可用")
        if not bool(support.get("supported", False)):
            return "当前系统不支持进程级采集"
        state = str(tencent.get("state") or "NOT_FOUND")
        if state in ("NOT_FOUND", "UNKNOWN"):
            return "未发现正在运行的腾讯会议桌面客户端"
        if not bool(tencent.get("sessionFound", False)) and not bool(tencent.get("audioActive", False)):
            return "已发现腾讯会议进程，但尚未发现可采集的音频会话"
        if not bool(tencent.get("captureAvailable", True)):
            return "腾讯会议当前不具备独立采集条件"
        return "腾讯会议当前没有可用的独立音频源"

    @staticmethod
    def _tencent_source_id(tencent: dict[str, Any]) -> str | None:
        root_pid = _positive_int_or_none(tencent.get("rootProcessId")) or _positive_int_or_none(
            tencent.get("captureProcessId")
        )
        return f"tencent:{root_pid}" if root_pid is not None else None

    # ------------------------------------------------------------------ 视图叠加

    def decorate(
        self,
        snapshot: dict[str, Any],
        capture_snapshot: dict[str, Any] | None,
        audio_snapshot: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """把实时采集状态/音频统计叠加到发现快照（返回新 dict，不修改缓存）。"""
        source = copy.deepcopy(snapshot)
        capture = capture_snapshot or {}
        audio = audio_snapshot or {}
        self._sync_fallback_history(capture)

        capture_state = capture.get("state")
        capturing = capture_state in ("starting", "capturing")
        actual = capture.get("captureSource") if isinstance(capture.get("captureSource"), dict) else {}
        requested = capture.get("requestedSource") if isinstance(capture.get("requestedSource"), dict) else {}
        fallback = capture.get("fallback") if isinstance(capture.get("fallback"), dict) else {}

        tencent = source.get("tencentMeeting") if isinstance(source.get("tencentMeeting"), dict) else {}
        tencent = copy.deepcopy(tencent)
        tencent["capturing"] = False
        tencent["dataReceived"] = False

        tencent_pids = {
            pid
            for pid in (
                _positive_int_or_none(item.get("processId"))
                for item in (tencent.get("processes") or [])
                if isinstance(item, dict)
            )
            if pid is not None
        }
        target_source_id = str(requested.get("sourceId") or actual.get("sourceId") or "")
        target_pid = _positive_int_or_none(requested.get("processId")) or _positive_int_or_none(
            actual.get("processId")
        )
        target_is_tencent = (
            target_source_id.startswith("tencent:")
            or requested.get("attribution") == "tencent_meeting"
            or (target_pid is not None and target_pid in tencent_pids and actual.get("captureMode") == "process_loopback")
        )
        fallback_target = str(fallback.get("targetSourceId") or "")
        fallback_from_tencent = (
            bool(fallback.get("used"))
            and fallback.get("fromMode") == "process"
            and (
                fallback_target.startswith("tencent:")
                or requested.get("attribution") == "tencent_meeting"
            )
        )

        if capture_state == "capturing" and capture.get("mode") == "process" and target_is_tencent:
            frames_received = int(capture.get("framesReceived") or 0)
            data_received = bool(capture.get("dataReceived")) and frames_received > 0
            tencent["capturing"] = True
            tencent["dataReceived"] = data_received
            tencent["state"] = "DATA_RECEIVED" if data_received else "CAPTURING"
            tencent["failureReason"] = None
            tencent["failureCode"] = None
        elif capture_state == "error" and (
            target_is_tencent or self._policy == POLICY_PREFER_TENCENT
        ):
            tencent["state"] = "FAILED"
            tencent["failureCode"] = _str_or_none(capture.get("errorCode")) or "capture_failed"
            tencent["failureReason"] = _str_or_none(capture.get("error")) or "腾讯会议独立采集失败"
        elif capture_state == "capturing" and fallback_from_tencent:
            tencent["state"] = "FAILED"
            tencent["failureCode"] = _str_or_none(fallback.get("code")) or "capture_failed"
            tencent["failureReason"] = _str_or_none(fallback.get("reason")) or "腾讯会议独立采集失败，已回退到系统回环"
        source["tencentMeeting"] = tencent

        audio_view = _audio_view(audio)
        capture_view = {
            "state": capture_state or "idle",
            "since": capture.get("since"),
            "generation": capture.get("generation"),
            "requestId": capture.get("requestId"),
            "mode": capture.get("mode"),
            "deviceId": capture.get("deviceId"),
            "error": capture.get("error"),
            "errorCode": capture.get("errorCode"),
            "captureSource": capture.get("captureSource"),
            "requestedSource": capture.get("requestedSource"),
            "fallback": capture.get("fallback"),
            "framesReceived": int(capture.get("framesReceived") or 0),
            "dataReceived": bool(capture.get("dataReceived")),
            "lastFrameAtMs": capture.get("lastFrameAtMs"),
            "audio": audio_view,
        }

        source["capture"] = capture_view
        source["audio"] = audio_view
        source["selection"] = self.selection(
            capturing=bool(capturing or capture_state in ("starting", "capturing", "stopping"))
        )
        source["lastPlan"] = self._last_plan.to_dict() if self._last_plan is not None else None
        source["fallbackHistory"] = list(self._fallback_history)
        source["lastFallback"] = self._fallback_history[-1] if self._fallback_history else None
        return source

    def status(
        self,
        capture_snapshot: dict[str, Any] | None,
        audio_snapshot: dict[str, Any] | None,
        *,
        snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """供 ``/api/audio/status`` 使用：不触发 sidecar 扫描，仅叠加缓存发现结果。"""
        base = snapshot
        if base is None:
            base = self._discovery.last_snapshot
        if base is None:
            base = _unknown_snapshot()
        return self.decorate(base, capture_snapshot, audio_snapshot)

    def _sync_fallback_history(self, capture: dict[str, Any]) -> None:
        fallback = capture.get("fallback")
        if not isinstance(fallback, dict) or not fallback.get("used"):
            return
        key = (
            capture.get("generation"),
            fallback.get("code"),
            fallback.get("fromMode"),
            fallback.get("targetSourceId"),
        )
        if key == self._last_fallback_key:
            return
        self._last_fallback_key = key
        record = {
            "used": True,
            "fromMode": fallback.get("fromMode"),
            "toMode": fallback.get("toMode"),
            "reason": fallback.get("reason"),
            "code": fallback.get("code"),
            "targetSourceId": fallback.get("targetSourceId"),
            "generation": capture.get("generation"),
            "timestamp": int(time.time() * 1000),
        }
        self._fallback_history.append(record)
        if self._logger is not None:
            self._logger.warning(
                "audio capture fallback: from=%s to=%s code=%s",
                record["fromMode"],
                record["toMode"],
                record["code"],
            )


def _find_application(
    snapshot: dict[str, Any],
    *,
    source_id: str | None,
    process_id: int | None,
) -> dict[str, Any] | None:
    applications = snapshot.get("applications")
    if not isinstance(applications, list):
        return None
    if source_id is not None:
        for item in applications:
            if isinstance(item, dict) and _str_or_none(item.get("sourceId")) == source_id:
                return item
    if process_id is not None:
        for item in applications:
            if isinstance(item, dict) and _positive_int_or_none(item.get("processId")) == process_id:
                return item
    return None


def _find_device(snapshot: dict[str, Any], device_id: str) -> dict[str, Any] | None:
    devices = snapshot.get("devices")
    if not isinstance(devices, list):
        return None
    for item in devices:
        if (
            isinstance(item, dict)
            and _str_or_none(item.get("deviceId")) == device_id
            and item.get("direction") == "playback"
        ):
            return item
    return None


def _audio_view(audio: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "frames",
        "bytes",
        "gaps",
        "gapEvents",
        "duplicates",
        "invalid",
        "tooLarge",
        "rateLimited",
        "timestampRegressions",
        "dropped",
        "lastFrameAtMs",
        "lastPeakDbfs",
        "peakDbfs",
        "lastRmsDbfs",
        "sessions",
    )
    return {key: audio.get(key) for key in keys}


def _unknown_snapshot() -> dict[str, Any]:
    return {
        "supported": False,
        "platform": "unknown",
        "windowsBuild": 0,
        "scannedAt": None,
        "durationMs": 0,
        "processLoopback": {
            "supported": False,
            "minimumBuild": 20348,
            "windowsBuild": 0,
            "apiPresent": False,
            "mode": "unavailable",
            "reason": "not_scanned",
        },
        "devices": [],
        "applications": [],
        "audioSessions": [],
        "tencentMeeting": {
            "state": "UNKNOWN",
            "failureReason": "尚未扫描音频来源",
            "failureCode": "not_scanned",
            "appFound": False,
            "sessionFound": False,
            "audioActive": False,
            "captureAvailable": False,
            "capturing": False,
            "dataReceived": False,
            "processLoopbackSupported": False,
            "rootProcessId": None,
            "captureProcessId": None,
            "processes": [],
            "sessions": [],
            "note": None,
        },
        "browser": {
            "detected": False,
            "sessions": [],
            "note": "浏览器级音频：仅能识别/采集整个浏览器输出，无法隔离腾讯会议标签页。",
        },
        "warnings": [],
        "discovery": {
            "source": "none",
            "cached": False,
            "stale": False,
            "durationMs": 0,
            "error": None,
        },
    }


def _str_or_none(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _positive_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and int(value) > 0:
        return int(value)
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


__all__ = [
    "BROWSER_LEVEL_NOTE",
    "POLICIES",
    "POLICY_AUTO",
    "POLICY_LOOPBACK_ONLY",
    "POLICY_MANUAL_APP",
    "POLICY_MANUAL_DEVICE",
    "POLICY_PREFER_TENCENT",
    "AudioSourceManager",
    "CapturePlan",
    "SourcePlanError",
]
