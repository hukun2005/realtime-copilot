"""Windows 音频来源发现：通过一次性 sidecar 扫描并缓存结果。

设计约束：
- 发现由 C# sidecar 的 ``--scan-audio`` 完成（设备 / 音频会话 / 进程 / 腾讯会议 / 兼容性）；
- Core 不伪造任何设备或应用，没有 sidecar 或非 Windows 时返回明确错误；
- 并发扫描合并为一次子进程调用，结果按 TTL 缓存，避免 UI 轮询造成高频子进程；
- 失败时保留上一次成功结果并标记 stale，同时暴露真实错误。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

#: 侧车子进程扫描结果的最大字符数（防御异常输出）。
MAX_OUTPUT_CHARS = 2_000_000

#: 单次发现允许的最大数组长度，保证内存与 IPC 负载有界。
MAX_DEVICES = 64
MAX_APPLICATIONS = 256
MAX_SESSIONS = 512
MAX_TENCENT_PROCESSES = 64
MAX_TENCENT_SESSIONS = 128
MAX_BROWSER_SESSIONS = 64
MAX_WARNINGS = 20
MAX_TEXT = 512

TENCENT_DISCOVERY_STATES = frozenset(
    {
        "NOT_FOUND",
        "APP_FOUND",
        "SESSION_FOUND",
        "AUDIO_ACTIVE",
        "CAPTURE_AVAILABLE",
        "KNOWN_ONLY",
        "UNKNOWN",
    }
)

SidecarRunner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]


class DiscoveryError(Exception):
    """扫描失败（携带稳定错误码）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def default_sidecar_runner(command: list[str], timeout_seconds: float) -> tuple[int, str, str]:
    """以 ``command + ['--scan-audio']`` 启动子进程并读取 stdout/stderr。"""
    process = await asyncio.create_subprocess_exec(
        *command,
        "--scan-audio",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise DiscoveryError(
            "discovery_timeout",
            f"audio discovery sidecar timed out after {timeout_seconds:.1f}s",
        ) from exc
    return (
        process.returncode if process.returncode is not None else 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


class AudioDiscoveryService:
    """音频来源发现服务（设备 + 应用音频会话 + 腾讯会议 + 进程级兼容性）。"""

    def __init__(
        self,
        sidecar_command: list[str] | tuple[str, ...],
        *,
        platform: str | None = None,
        runner: SidecarRunner | None = None,
        ttl_seconds: float = 3.0,
        timeout_seconds: float = 10.0,
        logger: Any | None = None,
    ) -> None:
        self._command = list(sidecar_command)
        self._platform = platform if platform is not None else sys.platform
        self._runner = runner or default_sidecar_runner
        self._ttl = max(0.0, ttl_seconds)
        self._timeout = max(0.1, timeout_seconds)
        self._logger = logger
        self._lock = asyncio.Lock()
        self._cache: dict[str, Any] | None = None
        self._cache_at = 0.0
        self._last_good: dict[str, Any] | None = None

    @property
    def sidecar_command(self) -> list[str]:
        """配置的 sidecar 命令（只读副本）。"""
        return list(self._command)

    @property
    def last_snapshot(self) -> dict[str, Any] | None:
        """最近一次成功的扫描结果；从未成功时为 None。"""
        return copy.deepcopy(self._last_good) if self._last_good is not None else None

    def cache_status(self) -> dict[str, Any]:
        """缓存与最近成功扫描的元数据（供诊断）。"""
        if self._cache is None:
            return {"cached": False, "ageMs": None, "hasSnapshot": self._last_good is not None}
        return {
            "cached": True,
            "ageMs": int((time.monotonic() - self._cache_at) * 1000),
            "hasSnapshot": self._last_good is not None,
        }

    async def scan(self, *, force: bool = False) -> dict[str, Any]:
        """扫描音频来源；带 TTL 缓存并合并并发请求。"""
        now = time.monotonic()
        if not force and self._cache is not None and now - self._cache_at < self._ttl:
            return self._with_metadata(copy.deepcopy(self._cache), cached=True, duration_ms=0)

        async with self._lock:
            now = time.monotonic()
            if not force and self._cache is not None and now - self._cache_at < self._ttl:
                return self._with_metadata(copy.deepcopy(self._cache), cached=True, duration_ms=0)

            started = time.monotonic()
            try:
                snapshot = await self._scan_once()
            except DiscoveryError as exc:
                return self._failure(exc)
            except Exception as exc:  # 发现失败必须转为可见错误，不能抛给 UI 轮询
                return self._failure(DiscoveryError("discovery_failed", f"audio discovery failed: {exc}"))

            duration_ms = int((time.monotonic() - started) * 1000)
            snapshot["durationMs"] = duration_ms
            snapshot = _sanitize_snapshot(snapshot)
            self._cache = snapshot
            self._cache_at = time.monotonic()
            result = self._with_metadata(copy.deepcopy(snapshot), cached=False, duration_ms=duration_ms)
            self._last_good = copy.deepcopy(result)
            return result

    async def _scan_once(self) -> dict[str, Any]:
        if self._platform != "win32":
            raise DiscoveryError("unsupported_platform", "audio auto-discovery is only available on Windows")
        if not self._command:
            raise DiscoveryError("discovery_unavailable", "no audio sidecar command is configured for discovery")

        try:
            code, stdout, stderr = await self._runner(list(self._command), self._timeout)
        except DiscoveryError:
            raise
        except FileNotFoundError as exc:
            raise DiscoveryError("discovery_unavailable", f"audio sidecar command was not found: {exc}") from exc
        except OSError as exc:
            raise DiscoveryError("discovery_unavailable", f"could not start audio sidecar: {exc}") from exc

        if len(stdout) > MAX_OUTPUT_CHARS:
            raise DiscoveryError("discovery_invalid_output", "audio discovery output exceeded the size limit")
        if code != 0:
            detail = " ".join(stderr.split())[:300]
            raise DiscoveryError("discovery_failed", f"audio discovery exited with code {code}: {detail or 'no stderr'}")
        try:
            raw = json.loads(stdout)
        except (json.JSONDecodeError, ValueError) as exc:
            raise DiscoveryError("discovery_invalid_output", "audio discovery returned invalid JSON") from exc
        if not isinstance(raw, dict):
            raise DiscoveryError("discovery_invalid_output", "audio discovery must return a JSON object")
        for key in ("devices", "applications", "audioSessions", "tencentMeeting", "processLoopback", "browser"):
            if key not in raw:
                raise DiscoveryError("discovery_invalid_output", f"audio discovery output is missing '{key}'")
        if not isinstance(raw["devices"], list) or not isinstance(raw["applications"], list):
            raise DiscoveryError("discovery_invalid_output", "audio discovery devices/applications must be arrays")
        if not isinstance(raw["tencentMeeting"], dict) or not isinstance(raw["processLoopback"], dict):
            raise DiscoveryError("discovery_invalid_output", "audio discovery tencentMeeting/processLoopback must be objects")
        return raw

    def _failure(self, exc: DiscoveryError) -> dict[str, Any]:
        if self._logger is not None:
            self._logger.warning("audio discovery failed: %s (%s)", exc.code, exc.message)
        error = {"code": exc.code, "message": exc.message}
        if self._last_good is not None:
            stale = copy.deepcopy(self._last_good)
            stale["discovery"] = self._discovery_meta(
                cached=True,
                duration_ms=0,
                error=error,
                stale=True,
            )
            warnings = list(stale.get("warnings") or [])
            message = f"audio discovery failed, showing last known result: {exc.message}"
            if message not in warnings:
                warnings.append(message)
            stale["warnings"] = warnings[-MAX_WARNINGS:]
            return stale

        now_ms = int(time.time() * 1000)
        return {
            "supported": False,
            "platform": "windows" if self._platform == "win32" else self._platform,
            "windowsBuild": 0,
            "scannedAt": now_ms,
            "durationMs": 0,
            "processLoopback": {
                "supported": False,
                "minimumBuild": 20348,
                "windowsBuild": 0,
                "apiPresent": False,
                "mode": "unavailable",
                "reason": exc.code,
            },
            "devices": [],
            "applications": [],
            "audioSessions": [],
            "tencentMeeting": {
                "state": "UNKNOWN",
                "failureReason": exc.message,
                "failureCode": exc.code,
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
                "note": "音频来源发现不可用",
            },
            "browser": {
                "detected": False,
                "sessions": [],
                "note": "浏览器级音频：无法隔离腾讯会议标签页。",
            },
            "warnings": [exc.message],
            "discovery": self._discovery_meta(cached=False, duration_ms=0, error=error, stale=False),
        }

    def _with_metadata(self, snapshot: dict[str, Any], *, cached: bool, duration_ms: int) -> dict[str, Any]:
        snapshot["discovery"] = self._discovery_meta(
            cached=cached,
            duration_ms=duration_ms,
            error=None,
            stale=False,
        )
        return snapshot

    @staticmethod
    def _discovery_meta(
        *,
        cached: bool,
        duration_ms: int,
        error: dict[str, str] | None,
        stale: bool,
    ) -> dict[str, Any]:
        return {
            "source": "sidecar",
            "cached": cached,
            "stale": stale,
            "durationMs": duration_ms,
            "error": error,
        }


def _sanitize_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    """限制数组/字符串长度，保证快照结构稳定且内存有界。"""
    snapshot = copy.deepcopy(raw)
    snapshot["supported"] = bool(raw.get("supported", True))
    snapshot["platform"] = str(raw.get("platform") or "windows")[:64]
    snapshot["windowsBuild"] = _as_int(raw.get("windowsBuild"))

    support = raw.get("processLoopback") if isinstance(raw.get("processLoopback"), dict) else {}
    snapshot["processLoopback"] = {
        "supported": bool(support.get("supported", False)),
        "minimumBuild": _as_int(support.get("minimumBuild"), 20348),
        "windowsBuild": _as_int(support.get("windowsBuild")),
        "apiPresent": bool(support.get("apiPresent", False)),
        "mode": str(support.get("mode") or "unavailable")[:64],
        "reason": _optional_text(support.get("reason")),
    }

    snapshot["devices"] = [
        _sanitize_mapping(item) for item in _as_list(raw.get("devices"))[:MAX_DEVICES] if isinstance(item, dict)
    ]
    snapshot["applications"] = [
        _sanitize_mapping(item)
        for item in _as_list(raw.get("applications"))[:MAX_APPLICATIONS]
        if isinstance(item, dict)
    ]
    snapshot["audioSessions"] = [
        _sanitize_mapping(item)
        for item in _as_list(raw.get("audioSessions"))[:MAX_SESSIONS]
        if isinstance(item, dict)
    ]

    tencent = raw.get("tencentMeeting") if isinstance(raw.get("tencentMeeting"), dict) else {}
    state = str(tencent.get("state") or "UNKNOWN")
    if state not in TENCENT_DISCOVERY_STATES:
        state = "UNKNOWN"
    tencent_processes = [
        _sanitize_mapping(item)
        for item in _as_list(tencent.get("processes"))[:MAX_TENCENT_PROCESSES]
        if isinstance(item, dict)
    ]
    tencent_sessions = [
        _sanitize_mapping(item)
        for item in _as_list(tencent.get("sessions"))[:MAX_TENCENT_SESSIONS]
        if isinstance(item, dict)
    ]
    snapshot["tencentMeeting"] = {
        "state": state,
        "failureReason": _optional_text(tencent.get("failureReason")),
        "failureCode": _optional_text(tencent.get("failureCode")),
        "appFound": bool(tencent.get("appFound", False)),
        "sessionFound": bool(tencent.get("sessionFound", False)),
        "audioActive": bool(tencent.get("audioActive", False)),
        "captureAvailable": bool(tencent.get("captureAvailable", False)),
        "capturing": False,
        "dataReceived": False,
        "processLoopbackSupported": bool(
            tencent.get("processLoopbackSupported", snapshot["processLoopback"]["supported"])
        ),
        "rootProcessId": _optional_positive_int(tencent.get("rootProcessId")),
        "captureProcessId": _optional_positive_int(tencent.get("captureProcessId")),
        "processes": tencent_processes,
        "sessions": tencent_sessions,
        "note": _optional_text(tencent.get("note")),
    }

    browser = raw.get("browser") if isinstance(raw.get("browser"), dict) else {}
    snapshot["browser"] = {
        "detected": bool(browser.get("detected", False)),
        "sessions": [
            _sanitize_mapping(item)
            for item in _as_list(browser.get("sessions"))[:MAX_BROWSER_SESSIONS]
            if isinstance(item, dict)
        ],
        "note": _optional_text(browser.get("note"))
        or "浏览器级音频：仅能识别/采集整个浏览器输出，无法隔离腾讯会议标签页。",
    }

    snapshot["warnings"] = [
        str(item)[:MAX_TEXT] for item in _as_list(raw.get("warnings"))[:MAX_WARNINGS] if item is not None
    ]
    snapshot["scannedAt"] = _as_int(raw.get("scannedAt"))
    snapshot["durationMs"] = _as_int(raw.get("durationMs"))
    return snapshot


def _sanitize_mapping(item: dict[str, Any]) -> dict[str, Any]:
    # 不递归深拷贝未知对象；顶层数组元素只保留 JSON 值并截断长字符串。
    sanitized: dict[str, Any] = {}
    for key, value in item.items():
        if isinstance(value, str):
            sanitized[str(key)[:64]] = value[:MAX_TEXT]
        elif isinstance(value, (int, float, bool)) or value is None:
            sanitized[str(key)[:64]] = value
        elif isinstance(value, list):
            sanitized[str(key)[:64]] = value[:32]
        elif isinstance(value, dict):
            sanitized[str(key)[:64]] = value
    return sanitized


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    return default


def _optional_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and int(value) > 0:
        return int(value)
    return None


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:MAX_TEXT] if text else None


__all__ = [
    "TENCENT_DISCOVERY_STATES",
    "AudioDiscoveryService",
    "DiscoveryError",
    "default_sidecar_runner",
]
