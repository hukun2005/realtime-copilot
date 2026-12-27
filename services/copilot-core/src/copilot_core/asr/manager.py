"""ASR 运行时：Provider 生命周期、Segment 消费、结果校验与事件广播。"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from copilot_protocol import make_asr_error, make_asr_result, make_asr_status

from ..evaluation.latency import percentile
from ..evaluation.metrics import partial_stability
from ..tickets import TicketIssuer
from .glossary import Glossary
from .provider import AsrError, AsrProvider, AsrResult
from .state import AsrState, AsrStatusTracker
from .stream import AsrStreamError, AsrStreamTracker
from .vad import SOURCES, SpeechSegment


class AsrManager:
    """管理一个采集会话的 ASR：每来源串行消费、结果校验、状态广播。"""

    def __init__(
        self,
        *,
        pipeline: Any,
        tickets: TicketIssuer,
        provider: AsrProvider,
        generation: int,
        broadcast: Callable[[Any], Awaitable[None]],
        segment_timeout_seconds: float = 15.0,
        tracker: AsrStatusTracker | None = None,
        stream_tracker: AsrStreamTracker | None = None,
        logger: Any = None,
        current_generation: Callable[[], int] | None = None,
        glossary: Glossary | None = None,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.2,
        max_revisions: int = 50,
        max_segment_age_seconds: float = 8.0,
        latency: Any = None,
    ) -> None:
        self._pipeline = pipeline
        self._tickets = tickets
        self._provider = provider
        self._generation = generation
        self._broadcast = broadcast
        self._segment_timeout = segment_timeout_seconds
        self._tracker = tracker or AsrStatusTracker()
        self._streams = stream_tracker or AsrStreamTracker()
        self._logger = logger
        self._tasks: list[asyncio.Task[None]] = []
        self._active = False
        self._partials = 0
        self._finals = 0
        self._errors = 0
        self._error_codes: dict[str, int] = {}
        self._by_source: dict[str, dict[str, int]] = {}
        self._current_generation = current_generation
        self._glossary = glossary if glossary is not None else Glossary.default()
        self._max_retries = max(0, max_retries)
        self._retry_backoff = max(0.0, retry_backoff_seconds)
        self._retries = 0
        self._glossary_corrections = 0
        self._glossary_terms: dict[str, int] = {}
        self._revisions: deque[dict[str, Any]] = deque(maxlen=max(1, max_revisions))
        self._final_latency_ms: deque[float] = deque(maxlen=200)
        self._segment_started: dict[str, float] = {}
        # V2.1：final 去重（相同 segment + 相同文本重复到达时不再重复广播/修订）、partial 稳定性与数字修订统计。
        self._finalized_raw: dict[str, str] = {}
        self._finalized_order: deque[str] = deque()
        self._duplicate_finals = 0
        self._number_corrections = 0
        self._partial_texts: dict[str, list[str]] = {}
        self._partial_stability: deque[float] = deque(maxlen=100)
        # V2.1：排队等待延迟、过期片段（避免对过旧语音发起无意义识别）。
        self._max_segment_age = max(0.0, max_segment_age_seconds)
        self._queue_latency_ms: deque[float] = deque(maxlen=200)
        self._expired_segments = 0
        # V2.1.1：每个 Segment 的 VAD 结束静音、排队等待、识别耗时与端到端（语音结束→Final）耗时。
        self._segment_latency: deque[dict[str, Any]] = deque(maxlen=100)
        self._latency = latency

    @property
    def state(self) -> AsrState:
        return self._tracker.state

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def active(self) -> bool:
        return self._active

    def snapshot(self) -> dict[str, Any]:
        """``/healthz`` 的 ``asr`` 片段。"""
        return {
            "state": self._tracker.state.value,
            "since": self._tracker.since_ms,
            "provider": self._tracker.provider,
            "generation": self._generation,
            "errorCode": self._tracker.error_code,
            "error": self._tracker.error,
            "partials": self._partials,
            "finals": self._finals,
            "errors": self._errors,
            "errorCodes": dict(self._error_codes),
            "bySource": {key: dict(value) for key, value in self._by_source.items()},
            "retries": self._retries,
            "latencySamples": len(self._final_latency_ms),
            "latencyP50Ms": round(percentile(list(self._final_latency_ms), 50), 1),
            "latencyP95Ms": round(percentile(list(self._final_latency_ms), 95), 1),
            "duplicateFinals": self._duplicate_finals,
            "expiredSegments": self._expired_segments,
            "queueSamples": len(self._queue_latency_ms),
            "queueP50Ms": round(percentile(list(self._queue_latency_ms), 50), 1),
            "queueP95Ms": round(percentile(list(self._queue_latency_ms), 95), 1),
            "latencyBreakdown": {
                "queueP50Ms": round(percentile(list(self._queue_latency_ms), 50), 1),
                "queueP95Ms": round(percentile(list(self._queue_latency_ms), 95), 1),
                "asrP50Ms": round(percentile(list(self._final_latency_ms), 50), 1),
                "asrP95Ms": round(percentile(list(self._final_latency_ms), 95), 1),
            },
            "partialStability": (
                round(sum(self._partial_stability) / len(self._partial_stability), 3)
                if self._partial_stability
                else 1.0
            ),
            "errorRate": round(
                self._errors / max(1, self._finals + self._errors), 4
            ),
            "vadEndToFinalP50Ms": round(
                percentile(
                    [item["vadEndToFinalMs"] for item in self._segment_latency], 50
                ),
                1,
            ),
            "vadEndToFinalP95Ms": round(
                percentile(
                    [item["vadEndToFinalMs"] for item in self._segment_latency], 95
                ),
                1,
            ),
            "segmentLatency": list(self._segment_latency)[-20:],
            "glossary": {
                "corrections": self._glossary_corrections,
                "numbers": self._number_corrections,
                "terms": dict(self._glossary_terms),
            },
        }

    def revisions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """返回最近的转写修订记录（原始识别结果 + 修订结果），供受鉴权接口查看。"""
        items = list(self._revisions)[-max(1, limit) :]
        return [dict(item) for item in items]

    async def start(self) -> bool:
        """连接 Provider 并启动每来源消费者；失败进入 ERROR 并返回 False。"""
        if self._active:
            return True

        self._tracker.connecting(type(self._provider).__name__)
        await self._publish_status()

        try:
            if (
                self._current_generation is not None
                and self._current_generation() != self._generation
            ):
                raise AsrError("asr_stale_generation", "capture session has moved on")
            ticket = self._tickets.issue("asr", generation=self._generation)
            check = self._tickets.consume(ticket, purpose="asr", generation=self._generation)
            if not check.ok:
                raise AsrError("ticket_invalid", f"asr ticket rejected: {check.reason}")
            await self._provider.connect(ticket)
        except AsrError as error:
            self._tracker.fail(error.code, str(error))
            await self._publish_status()
            return False
        except Exception as error:  # Provider 的非预期失败也要归类
            self._tracker.fail("asr_failed", str(error))
            await self._publish_status()
            return False

        self._active = True
        self._tracker.ready()
        await self._publish_status()
        for source in SOURCES:
            self._tasks.append(asyncio.create_task(self._consume(source), name=f"asr-{source}"))
        return True

    async def stop(self) -> None:
        """停止消费者、取消 Provider 并回到 IDLE；可重复调用。"""
        if not self._active and not self._tasks:
            self._tracker.reset()
            with suppress(Exception):
                await self._provider.close()
            return
        self._active = False
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as error:
                if self._logger is not None:
                    self._logger.warning("asr consumer failed: %s", error)
        with suppress(Exception):
            await self._provider.close()
        self._tracker.reset()
        await self._publish_status()

    async def cancel_current(self) -> None:
        """取消当前识别（不改变状态）。"""
        with suppress(Exception):
            await self._provider.cancel()

    async def _consume(self, source: str) -> None:
        while self._active:
            try:
                segment = await asyncio.wait_for(self._pipeline.get_segment(source), timeout=1.0)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                return
            except Exception:
                return

            if not self._active:
                return
            now = time.monotonic()
            created_at = getattr(segment, "created_at", now)
            age = max(0.0, now - created_at)
            self._queue_latency_ms.append(round(age * 1000, 1))
            if self._max_segment_age > 0 and age > self._max_segment_age:
                # 过期片段：直接丢弃并释放，避免积压时对过旧语音继续识别/触发过期回答。
                self._expired_segments += 1
                release = getattr(self._pipeline, "release_segment", None)
                if release is not None:
                    release(segment)
                continue
            self._segment_started[segment.segment_id] = now
            if self._latency is not None:
                last_speech_mono, t0_source = _resolve_last_speech_monotonic(
                    segment, created_at
                )
                self._latency.mark_audio_end(
                    segment.segment_id,
                    source=segment.source,
                    vad_end_monotonic=created_at,
                    end_silence_ms=int(getattr(segment, "end_silence_ms", 0)),
                    last_speech_monotonic=last_speech_mono,
                    t0_source=t0_source,
                )
            await self._transcribe(segment)

    async def _transcribe(self, segment: SpeechSegment) -> None:
        attempt = 0
        emitted = False
        try:
            while True:
                try:
                    async with asyncio.timeout(self._segment_timeout):
                        async for result in self._provider.transcribe(segment):
                            if not self._active:
                                return
                            emitted = True
                            await self._accept(result, segment)
                    return
                except TimeoutError:
                    error = AsrError("asr_timeout", "asr transcription timed out", retryable=True)
                except AsrError as caught:
                    error = caught
                except Exception as caught:  # Provider 非预期失败
                    error = AsrError("asr_provider_error", str(caught), retryable=False)
                if not self._active:
                    return
                # 只有可重试错误且该片段尚未产出任何结果时才重试，避免 revision 冲突与重复输出。
                if error.retryable and not emitted and attempt < self._max_retries:
                    attempt += 1
                    self._retries += 1
                    if self._retry_backoff > 0:
                        await asyncio.sleep(self._retry_backoff * attempt)
                    continue
                code = error.code if isinstance(error, AsrError) else "asr_provider_error"
                retryable = bool(getattr(error, "retryable", False))
                await self._publish_error(code, str(error), segment.segment_id, retryable)
                return
        finally:
            self._segment_started.pop(segment.segment_id, None)
            release = getattr(self._pipeline, "release_segment", None)
            if release is not None:
                release(segment)

    async def _accept(self, result: AsrResult, segment: SpeechSegment) -> None:
        if not self._active:
            return
        if (
            self._current_generation is not None
            and self._current_generation() != self._generation
        ):
            await self._publish_error(
                "asr_stale_generation", "result belongs to an older session", segment.segment_id
            )
            return
        if result.segment_id != segment.segment_id or result.source != segment.source:
            await self._publish_error(
                "asr_provider_error", "provider returned a mismatched segment", segment.segment_id
            )
            return

        final_text = result.text
        if result.final:
            # 同一 segment 的 final 重复到达：文本一致则静默去重；不一致则报冲突。
            if result.segment_id in self._finalized_raw:
                if self._finalized_raw[result.segment_id] == result.text:
                    self._duplicate_finals += 1
                    return
                await self._publish_error(
                    "asr_segment_conflict",
                    "conflicting duplicate final for finalized segment",
                    result.segment_id,
                )
                return
            now = time.monotonic()
            started_at = self._segment_started.get(segment.segment_id)
            end_to_final_ms = round(max(0.0, now - getattr(segment, "created_at", now)) * 1000, 1)
            self._segment_latency.append(
                {
                    "segmentId": segment.segment_id,
                    "source": segment.source,
                    "endSilenceMs": int(getattr(segment, "end_silence_ms", 0)),
                    "queueMs": round(
                        max(0.0, (started_at - getattr(segment, "created_at", now)) * 1000)
                        if started_at is not None
                        else 0.0,
                        1,
                    ),
                    "recognitionMs": round(
                        max(0.0, (now - started_at) * 1000) if started_at is not None else 0.0, 1
                    ),
                    "vadEndToFinalMs": end_to_final_ms,
                }
            )
            if self._latency is not None:
                self._latency.mark_asr_final(segment.segment_id)
            glossary_result = self._glossary.normalize(result.text, confidence=result.confidence)
            final_text = glossary_result.text
            if glossary_result.changed:
                self._glossary_corrections += 1
                if glossary_result.number_changes:
                    self._number_corrections += 1
                for term in glossary_result.terms:
                    self._glossary_terms[term] = self._glossary_terms.get(term, 0) + 1
                self._revisions.append(
                    {
                        "segmentId": result.segment_id,
                        "source": result.source,
                        "rawText": result.text,
                        "text": final_text,
                        "terms": list(glossary_result.terms),
                        "numberChanges": [
                            f"{item.matched}→{item.replacement}"
                            for item in glossary_result.number_changes
                        ],
                        "confidence": result.confidence,
                        "tsMs": int(time.time() * 1000),
                    }
                )

        try:
            if result.final:
                self._streams.accept_final(
                    result.segment_id,
                    result.revision,
                    segment.start_ts_ns,
                    segment.end_ts_ns,
                    final_text,
                )
            else:
                self._streams.accept_partial(
                    result.segment_id,
                    result.revision,
                    segment.start_ts_ns,
                    segment.end_ts_ns,
                    result.text,
                )
        except AsrStreamError as error:
            await self._publish_error("asr_segment_conflict", str(error), segment.segment_id)
            return

        if result.final:
            self._finalized_raw[result.segment_id] = result.text
            self._finalized_order.append(result.segment_id)
            while len(self._finalized_order) > 512:
                expired = self._finalized_order.popleft()
                self._finalized_raw.pop(expired, None)
            texts = self._partial_texts.pop(result.segment_id, None)
            if texts:
                self._partial_stability.append(partial_stability(texts).stability)
        else:
            bucket = self._partial_texts.setdefault(result.segment_id, [])
            bucket.append(result.text)
            if len(bucket) > 12:
                del bucket[: len(bucket) - 12]

        stats = self._by_source.setdefault(result.source, {"partials": 0, "finals": 0})
        if result.final:
            self._finals += 1
            stats["finals"] += 1
            started = self._segment_started.get(result.segment_id)
            if started is not None:
                self._final_latency_ms.append(round((time.monotonic() - started) * 1000, 1))
        else:
            self._partials += 1
            stats["partials"] += 1
        event = make_asr_result(
            "asr.final" if result.final else "asr.partial",
            segment_id=result.segment_id,
            source=result.source,
            start_ts_ns=segment.start_ts_ns,
            end_ts_ns=segment.end_ts_ns,
            revision=result.revision,
            text=final_text if result.final else result.text,
            confidence=result.confidence,
            provider=type(self._provider).__name__,
        )
        await self._broadcast(event)

    async def _publish_error(
        self,
        code: str,
        message: str,
        segment_id: str | None = None,
        retryable: bool = False,
    ) -> None:
        # 同一次错误只计一次；先计数再广播，广播失败也保留已发生的错误。
        self._errors += 1
        self._error_codes[code] = self._error_codes.get(code, 0) + 1
        await self._broadcast(
            make_asr_error(code=code, message=message, segment_id=segment_id, retryable=retryable)
        )

    async def _publish_status(self) -> None:
        await self._broadcast(
            make_asr_status(
                state=self._tracker.state.value,
                since=self._tracker.since_ms,
                provider=self._tracker.provider,
                error_code=self._tracker.error_code,
                error=self._tracker.error,
            )
        )


def _resolve_last_speech_monotonic(
    segment: SpeechSegment, created_at: float
) -> tuple[float | None, str]:
    """把 VAD 记录的最后有效语音帧换算到 monotonic 时间；无法换算时返回 estimated。"""
    last_end_ns = int(getattr(segment, "last_speech_end_ts_ns", 0) or 0)
    vad_end_ns = int(getattr(segment, "vad_end_ts_ns", 0) or 0)
    if last_end_ns > 0 and vad_end_ns >= last_end_ns:
        # 仅在同一采集时间轴上做差，再用 Python monotonic 的 T1 回推，避免跨时钟基准相减。
        silence_seconds = (vad_end_ns - last_end_ns) / 1_000_000_000
        return created_at - silence_seconds, "vad"
    return None, "estimated"
