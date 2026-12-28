"""音频统计聚合：健康检查与日志的数据来源。"""

from __future__ import annotations

import os
from typing import Any

from ..asr.pipeline import AsrPipeline
from ..asr.vad import Segmenter
from ..config import AudioConfig
from .session import AudioSession
from .sink import InMemoryAudioSink
from .source_stats import SourceStats
from .stats import AudioCounters


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class AudioHub:
    """进程级音频统计与会话工厂。"""

    def __init__(self, config: AudioConfig) -> None:
        self._config = config
        self.counters = AudioCounters()
        self.sink = InMemoryAudioSink()
        self._sessions = 0
        self.source_stats: dict[str, SourceStats] = {}
        # V2.1.1：VAD 句尾静音可配置（默认 300ms，缩短无意义等待）；长句自适应延长避免截断。
        # 无真人语音样本时不得宣称该参数已通过真实面试验证。
        segmenter = Segmenter(
            end_silence_ms=_env_int("RTC_VAD_END_SILENCE_MS", 300),
            adaptive_end_silence=_env_bool("RTC_VAD_ADAPTIVE_END_SILENCE", True),
        )
        self.pipeline = AsrPipeline(segmenter=segmenter)

    def open_session(self) -> AudioSession:
        """为一条新音频连接创建会话。

        Returns:
            共享本 hub 计数与 sink 的会话。
        """
        self._sessions += 1
        return AudioSession(
            counters=self.counters,
            sink=self.sink,
            max_frame_bytes=self._config.max_frame_bytes,
            max_frames_per_second=self._config.max_frames_per_second,
            burst_frames=self._config.burst_frames,
            max_invalid_per_second=self._config.max_invalid_per_second,
            max_rate_violations_per_second=self._config.max_rate_violations_per_second,
            source_stats=self.source_stats,
            vad_ingest=self.pipeline.ingest,
        )

    def close_session(self) -> None:
        """会话结束时递减活跃计数。"""
        self._sessions = max(0, self._sessions - 1)

    def snapshot(self) -> dict[str, Any]:
        """生成 ``/healthz`` 的 ``audio`` 片段。"""
        counters = self.counters
        return {
            "frames": counters.frames,
            "bytes": counters.bytes_received,
            "gaps": counters.gaps,
            "gapEvents": counters.gap_events,
            "duplicates": counters.duplicates,
            "invalid": counters.invalid,
            "tooLarge": counters.too_large,
            "rateLimited": counters.rate_limited,
            "timestampRegressions": counters.timestamp_regressions,
            "dropped": counters.dropped,
            "lastFrameTsNs": counters.last_frame_ts_ns,
            "lastFrameAtMs": (
                int(self.sink.last_frame_at * 1000) if self.sink.last_frame_at is not None else None
            ),
            "lastPeakDbfs": counters.last_peak_dbfs,
            "peakDbfs": counters.peak_dbfs,
            "lastRmsDbfs": counters.last_rms_dbfs,
            "errorCodes": dict(counters.error_codes),
            "sessions": self._sessions,
            "sinkFrames": self.sink.frames,
            "vad": self.pipeline.snapshot(),
            "sources": {
                name: stats.snapshot() for name, stats in self.source_stats.items()
            },
        }

    @property
    def active_sessions(self) -> int:
        """当前活跃的音频连接数。"""
        return self._sessions
