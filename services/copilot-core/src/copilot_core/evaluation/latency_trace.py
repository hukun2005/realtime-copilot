"""V2.1.1 / V2.1.2：端到端延迟追踪（T0–T7），有界样本，不伪造真实环境数据。

时间戳定义（详见 docs/PERFORMANCE.md）：

- T0：面试官最后一帧有效语音结束。V2.1.2 起优先使用 VAD 记录的最后有效语音帧时间
  （SpeechSegment.last_speech_end_ts_ns / vad_end_ts_ns，结合 Python monotonic 的 T1 换算）；
  无法取得真实最后语音帧时回退为 ``T1 - end_silence_ms`` 并标记 ``t0Source=estimated``；
- T1：VAD 判定语音结束（SpeechSegment.created_at，单调时钟）；
- T2：ASR Final 到达（AsrManager 接受 final 时）；
- T3：问题识别完成（QuestionEngine.ingest_final 返回问题，或 Partial 触发草稿时）；
- T4：Answer Runtime 开始生成（task.started_at）；
- T5：模型首个有效 Token 到达（首个非空 delta）；
- T6：Electron 收到首个可读 answer.delta（桌面端上报 wall clock ms，仅首个有效 delta）；
- T7：悬浮窗首段答案在 Vue 更新 + 渲染帧后实际可见（桌面端上报 wall clock ms）。

时钟约束：

- 同一进程内耗时优先使用 monotonic（``t4Mono → t5Mono``）；
- 跨进程（Core ↔ Electron）事件只能使用 wall clock，受时钟跳变/偏移影响，报告中明确标注；
- 不将不同时间基准直接相减。

样本生命周期（V2.1.2）：

- ``draftState``：``normal_answer`` / ``draft_created`` / ``draft_confirmed`` /
  ``draft_replaced`` / ``draft_cancelled``；
- 已确认的临时草稿进入 ``draft_confirmed`` 统计并计入正式首段显示指标；
- 未确认/已替换/已撤销的草稿不计入正式回答成功率，仅计入草稿统计；
- 所有样本使用有界 deque（默认 200 条），不随会话无限增长。
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any

from .latency import percentile

_TERMINAL_STATES = frozenset({"completed", "cancelled", "failed"})


class EndToEndLatencyTracker:
    def __init__(self, *, max_samples: int = 200, environment: str = "unspecified") -> None:
        self._max_samples = max(1, max_samples)
        self._samples: deque[dict[str, Any]] = deque(maxlen=self._max_samples)
        self._by_segment: dict[str, dict[str, Any]] = {}
        self._by_question: dict[str, dict[str, Any]] = {}
        self._by_request: dict[str, dict[str, Any]] = {}
        self._segment_keys: deque[str] = deque()
        self._question_keys: deque[str] = deque()
        self._request_keys: deque[str] = deque()
        self._seq = 0
        self._overwrites = 0
        self._duplicate_requests = 0
        self._environment = environment or "unspecified"

    @property
    def environment(self) -> str:
        return self._environment

    def set_environment(self, environment: str) -> None:
        self._environment = environment or "unspecified"

    def _remember(self, store: dict[str, dict[str, Any]], keys: deque[str], key: str, sample: dict[str, Any]) -> None:
        if not key:
            return
        if key not in store:
            keys.append(key)
        store[key] = sample
        while len(keys) > self._max_samples:
            stale = keys.popleft()
            store.pop(stale, None)

    def _new(self, *, segment_id: str = "", source: str = "") -> dict[str, Any]:
        self._seq += 1
        sample: dict[str, Any] = {
            "seq": self._seq,
            "segmentId": segment_id,
            "source": source,
            "questionId": "",
            "requestId": "",
            "provider": "",
            "state": "open",
            "draft": False,
            "provisional": False,
            "draftState": "normal_answer",
            "t0Source": None,
            "t0Wall": None,
            "t0Mono": None,
            "t1Mono": None,
            "t1Wall": None,
            "t2Mono": None,
            "t2Wall": None,
            "t3Mono": None,
            "t3Wall": None,
            "t4Mono": None,
            "t4Wall": None,
            "t5Mono": None,
            "t5Wall": None,
            "t6Wall": None,
            "t7Wall": None,
            "draftCreatedWall": None,
            "draftResolvedWall": None,
            "draftConfirmedWall": None,
        }
        self._samples.append(sample)
        if segment_id:
            self._remember(self._by_segment, self._segment_keys, segment_id, sample)
        return sample

    def _for_segment(self, segment_id: str) -> dict[str, Any]:
        sample = self._by_segment.get(segment_id)
        return sample if sample is not None else self._new(segment_id=segment_id)

    def mark_audio_end(
        self,
        segment_id: str,
        *,
        source: str = "",
        vad_end_monotonic: float | None = None,
        end_silence_ms: int = 0,
        last_speech_monotonic: float | None = None,
        t0_source: str | None = None,
    ) -> None:
        """记录 T1（VAD 判定结束）与 T0（最后有效语音结束）。

        ``last_speech_monotonic`` 为 VAD 最后有效语音帧换算到 monotonic 的时间；
        缺失时按 ``T1 - end_silence_ms`` 估算并明确标记为 ``estimated``。
        """
        sample = self._for_segment(segment_id)
        if source:
            sample["source"] = source
        t1_mono = (vad_end_monotonic if vad_end_monotonic is not None else time.monotonic()) * 1000.0
        t1_wall = time.time() * 1000.0
        sample["t1Mono"] = t1_mono
        sample["t1Wall"] = t1_wall
        if last_speech_monotonic is not None:
            t0_mono = last_speech_monotonic * 1000.0
            sample["t0Mono"] = t0_mono
            sample["t0Wall"] = t1_wall - max(0.0, t1_mono - t0_mono)
            sample["t0Source"] = t0_source or "vad"
        else:
            silence = max(0.0, float(end_silence_ms))
            sample["t0Mono"] = t1_mono - silence
            sample["t0Wall"] = t1_wall - silence
            sample["t0Source"] = t0_source or "estimated"

    def mark_asr_final(self, segment_id: str) -> None:
        sample = self._for_segment(segment_id)
        if sample["t2Wall"] is not None:
            return
        sample["t2Mono"] = time.monotonic() * 1000.0
        sample["t2Wall"] = time.time() * 1000.0

    def mark_detection(self, segment_id: str, question_id: str) -> None:
        sample = self._for_segment(segment_id)
        sample["t3Mono"] = time.monotonic() * 1000.0
        sample["t3Wall"] = time.time() * 1000.0
        sample["questionId"] = question_id
        self._remember(self._by_question, self._question_keys, question_id, sample)

    def mark_runtime_start(
        self,
        *,
        question_id: str,
        request_id: str,
        started_at: float | None,
        segment_id: str = "",
        provider: str | None = None,
    ) -> None:
        sample = self._by_segment.get(segment_id) if segment_id else None
        if sample is None:
            sample = self._by_question.get(question_id)
        if sample is None:
            sample = self._new(segment_id=segment_id)
        elif sample.get("requestId") and sample["requestId"] != request_id:
            previous = sample
            if (
                previous.get("state") not in _TERMINAL_STATES
                and previous.get("draftState") == "draft_created"
            ):
                # 同一 Segment 在旧临时请求尚未终结时再次启动生成：记为重复模型请求（指标应为 0）。
                self._duplicate_requests += 1
            # 临时草稿被 Final 替换：为新请求创建独立样本，继承 T0–T3。
            sample = self._new(segment_id=previous["segmentId"], source=previous["source"])
            for key in (
                "t0Wall",
                "t0Mono",
                "t0Source",
                "t1Mono",
                "t1Wall",
                "t2Mono",
                "t2Wall",
                "t3Mono",
                "t3Wall",
            ):
                sample[key] = previous.get(key)
        if segment_id:
            self._remember(self._by_segment, self._segment_keys, segment_id, sample)
        sample["questionId"] = question_id
        if provider:
            sample["provider"] = provider
        if sample.get("t2Wall") is None:
            # Final 尚未到达就开始了生成：说明这是 Partial 提前创建的临时草稿。
            sample["provisional"] = True
            sample["draft"] = True
            sample["draftState"] = "draft_created"
            if sample.get("draftCreatedWall") is None:
                sample["draftCreatedWall"] = time.time() * 1000.0
        started = started_at if started_at is not None else time.monotonic()
        sample["t4Mono"] = started * 1000.0
        sample["t4Wall"] = time.time() * 1000.0
        sample["requestId"] = request_id
        self._remember(self._by_question, self._question_keys, question_id, sample)
        self._remember(self._by_request, self._request_keys, request_id, sample)

    def mark_first_token(self, request_id: str) -> None:
        sample = self._by_request.get(request_id)
        if sample is None:
            return
        if sample.get("t5Mono") is not None:
            return
        sample["t5Mono"] = time.monotonic() * 1000.0
        sample["t5Wall"] = time.time() * 1000.0

    def mark_draft_confirmed(self, request_id: str) -> bool:
        """Final 确认复用临时草稿：记录确认时间并进入已确认统计。"""
        sample = self._by_request.get(request_id)
        if sample is None:
            return False
        if sample.get("draftState") in ("draft_replaced", "draft_cancelled"):
            return False
        now = time.time() * 1000.0
        sample["draftState"] = "draft_confirmed"
        sample["draft"] = False
        sample["draftConfirmedWall"] = now
        sample["draftResolvedWall"] = now
        return True

    def mark_draft_replaced(self, request_id: str) -> bool:
        """Final 与临时草稿实质不同：记录替换时间（旧草稿不计入正式成功率）。"""
        sample = self._by_request.get(request_id)
        if sample is None:
            return False
        if sample.get("draftState") == "draft_confirmed":
            return False
        sample["draftState"] = "draft_replaced"
        sample["draft"] = False
        sample["draftResolvedWall"] = time.time() * 1000.0
        return True

    def mark_draft_cancelled(self, request_id: str) -> bool:
        """Final 否定/会话停止/被抢占：记录撤销时间。"""
        sample = self._by_request.get(request_id)
        if sample is None:
            return False
        if sample.get("draftState") == "draft_confirmed":
            return False
        sample["draftState"] = "draft_cancelled"
        sample["draft"] = False
        sample["draftResolvedWall"] = time.time() * 1000.0
        return True

    def mark_terminal(self, request_id: str, state: str, *, draft: bool = False) -> None:
        sample = self._by_request.get(request_id)
        if sample is None:
            sample = self._new()
            sample["requestId"] = request_id
            self._remember(self._by_request, self._request_keys, request_id, sample)
        if sample["state"] == "completed" and state != "completed":
            # 已完成样本不允许被迟到/过期事件改写。
            self._overwrites += 1
            return
        sample["state"] = state
        if draft and sample.get("draftState") in ("normal_answer", "draft_created"):
            sample["draft"] = True

    def mark_client(self, request_id: str, *, received_at_ms: float, displayed_at_ms: float) -> bool:
        sample = self._by_request.get(request_id)
        if sample is None:
            return False
        if sample.get("t6Wall") is not None or sample.get("t7Wall") is not None:
            # 同一请求只记录一次 T6/T7。
            return False
        received = float(received_at_ms)
        displayed = max(received, float(displayed_at_ms))
        sample["t6Wall"] = received
        sample["t7Wall"] = displayed
        return True

    @staticmethod
    def _diff(later: float | None, earlier: float | None) -> float | None:
        if later is None or earlier is None:
            return None
        return round(max(0.0, later - earlier), 1)

    @staticmethod
    def _summary(
        values: list[float], *, failed: int = 0, pending: int = 0
    ) -> dict[str, Any]:
        return {
            "samples": len(values),
            "success": len(values),
            "failed": failed,
            "pendingDisplay": pending,
            "p50Ms": round(percentile(values, 50), 1) if values else None,
            "p90Ms": round(percentile(values, 90), 1) if values else None,
            "p95Ms": round(percentile(values, 95), 1) if values else None,
        }

    def _compute(self, samples: list[dict[str, Any]]) -> dict[str, Any]:
        speech_to_display: list[float] = []
        speech_to_display_real_t0: list[float] = []
        final_to_display: list[float] = []
        first_token: list[float] = []
        final_to_detection: list[float] = []
        detection_to_runtime: list[float] = []
        runtime_to_token: list[float] = []
        token_to_client: list[float] = []
        client_to_display: list[float] = []
        draft_first_display: list[float] = []
        draft_runtime_to_display: list[float] = []
        confirmed_speech_to_display: list[float] = []
        final_resolution_latency: list[float] = []
        confirmed_final_confirm_latency: list[float] = []
        pending_display = 0
        failed_samples = 0
        draft_samples = 0
        t0_counts = {"vad": 0, "estimated": 0, "missing": 0}
        for sample in samples:
            draft_state = str(sample.get("draftState") or "normal_answer")
            is_provisional = bool(sample["provisional"]) or draft_state != "normal_answer"
            if is_provisional:
                draft_samples += 1
            if sample.get("state") == "failed":
                failed_samples += 1
            source = sample.get("t0Source")
            if source == "vad":
                t0_counts["vad"] += 1
            elif source == "estimated":
                t0_counts["estimated"] += 1
            else:
                t0_counts["missing"] += 1
            if sample["t4Mono"] is not None and sample["t5Mono"] is not None:
                value = self._diff(sample["t5Mono"], sample["t4Mono"])
                if value is not None:
                    first_token.append(value)
            if sample["t5Wall"] is not None and sample["t4Wall"] is not None:
                value = self._diff(sample["t5Wall"], sample["t4Wall"])
                if value is not None:
                    runtime_to_token.append(value)
            if sample["t2Wall"] is not None and sample["t3Wall"] is not None:
                value = self._diff(sample["t3Wall"], sample["t2Wall"])
                if value is not None:
                    final_to_detection.append(value)
            if sample["t3Wall"] is not None and sample["t4Wall"] is not None:
                value = self._diff(sample["t4Wall"], sample["t3Wall"])
                if value is not None:
                    detection_to_runtime.append(value)
            if sample["t5Wall"] is not None and sample["t6Wall"] is not None:
                value = self._diff(sample["t6Wall"], sample["t5Wall"])
                if value is not None:
                    token_to_client.append(value)
            if sample["t6Wall"] is not None and sample["t7Wall"] is not None:
                value = self._diff(sample["t7Wall"], sample["t6Wall"])
                if value is not None:
                    client_to_display.append(value)

            if is_provisional:
                # 草稿首段显示速度（所有已实际显示的临时草稿，按草稿状态单独归类）。
                if sample["t7Wall"] is not None:
                    value = self._diff(sample["t7Wall"], sample["t0Wall"])
                    if value is not None:
                        draft_first_display.append(value)
                    value = self._diff(sample["t7Wall"], sample["t4Wall"])
                    if value is not None:
                        draft_runtime_to_display.append(value)
                if draft_state == "draft_confirmed" and sample["t7Wall"] is not None:
                    value = self._diff(sample["t7Wall"], sample["t0Wall"])
                    if value is not None:
                        confirmed_speech_to_display.append(value)
                if draft_state in ("draft_confirmed", "draft_replaced", "draft_cancelled"):
                    resolved = sample.get("draftResolvedWall")
                    if resolved is not None and sample["t2Wall"] is not None:
                        value = self._diff(resolved, sample["t2Wall"])
                        if value is not None:
                            final_resolution_latency.append(value)
                if draft_state == "draft_confirmed":
                    confirmed_at = sample.get("draftConfirmedWall") or sample.get("draftResolvedWall")
                    if confirmed_at is not None and sample["t2Wall"] is not None:
                        value = self._diff(confirmed_at, sample["t2Wall"])
                        if value is not None:
                            confirmed_final_confirm_latency.append(value)

            # 正式首段显示：
            # - normal_answer：ASR Final → 首段显示、语音结束 → 首段显示；
            # - draft_confirmed：草稿已在 Final 前显示，计入语音结束→首段显示（真实用户体验），
            #   但不计入“ASR Final→首段显示”（否则会把提前显示误算成 Final 之后）。
            if draft_state in ("normal_answer", "draft_confirmed"):
                if sample["t7Wall"] is not None:
                    value = self._diff(sample["t7Wall"], sample["t0Wall"])
                    if value is not None:
                        speech_to_display.append(value)
                        if sample.get("t0Source") == "vad":
                            speech_to_display_real_t0.append(value)
                if draft_state == "normal_answer" and sample["t7Wall"] is not None:
                    value = self._diff(sample["t7Wall"], sample["t2Wall"])
                    if value is not None:
                        final_to_display.append(value)
            if sample["t7Wall"] is None and sample.get("state") != "open":
                pending_display += 1

        provisional_created = draft_samples
        confirmed = sum(1 for s in samples if s.get("draftState") == "draft_confirmed")
        replaced = sum(1 for s in samples if s.get("draftState") == "draft_replaced")
        cancelled = sum(1 for s in samples if s.get("draftState") == "draft_cancelled")
        draft_failed = sum(
            1
            for s in samples
            if (s["provisional"] or s.get("draftState") != "normal_answer")
            and s.get("state") == "failed"
        )
        unresolved = max(0, provisional_created - confirmed - replaced - cancelled - draft_failed)

        def rate(value: int) -> float:
            return round(value / provisional_created, 3) if provisional_created else 0.0

        return {
            "samples": len(samples),
            "withDisplay": len(final_to_display),
            "pendingDisplay": pending_display,
            "failedSamples": failed_samples,
            "draftSamples": draft_samples,
            "t0Source": t0_counts,
            "oldAnswerOverwrites": self._overwrites,
            "duplicateModelRequests": self._duplicate_requests,
            "provisional": {
                "created": provisional_created,
                "confirmed": confirmed,
                "replaced": replaced,
                "cancelled": cancelled,
                "failed": draft_failed,
                "unresolved": unresolved,
                "denominator": "provisionalCreated",
                "reuseRate": rate(confirmed),
                "replaceRate": rate(replaced),
                "cancelRate": rate(cancelled),
                "failureRate": rate(draft_failed),
            },
            "speechEndToFirstDisplay": self._summary(
                speech_to_display, failed=failed_samples, pending=pending_display
            ),
            "speechEndToFirstDisplayRealT0": self._summary(speech_to_display_real_t0),
            "asrFinalToFirstDisplay": self._summary(
                final_to_display, failed=failed_samples, pending=pending_display
            ),
            "firstToken": self._summary(first_token),
            "asrFinalToDetection": self._summary(final_to_detection),
            "detectionToRuntimeStart": self._summary(detection_to_runtime),
            "runtimeStartToFirstToken": self._summary(runtime_to_token),
            "firstTokenToClientReceive": self._summary(token_to_client),
            "clientReceiveToDisplay": self._summary(client_to_display),
            "draftFirstDisplay": self._summary(draft_first_display),
            "draftRuntimeStartToDisplay": self._summary(draft_runtime_to_display),
            "provisionalConfirmed": {
                "count": confirmed,
                "speechEndToFirstDisplay": self._summary(confirmed_speech_to_display),
                "finalConfirmLatency": self._summary(confirmed_final_confirm_latency),
            },
            "finalResolutionLatency": self._summary(final_resolution_latency),
        }

    def metrics(self) -> dict[str, Any]:
        samples = list(self._samples)
        overall = self._compute(samples)
        providers = sorted({str(s.get("provider") or "unknown") for s in samples})
        by_provider: dict[str, Any] = {}
        if len(providers) > 1 or (providers and providers[0] != "unknown"):
            for name in providers:
                subset = [s for s in samples if str(s.get("provider") or "unknown") == name]
                by_provider[name] = self._compute(subset)
        overall.update(
            {
                "environment": self._environment,
                "providers": providers,
                "timebase": {
                    "coreInternal": "monotonic (t4Mono→t5Mono)",
                    "crossProcess": "wall clock ms (T5/T6/T7)，受时钟跳变与进程间偏移影响",
                },
                "recent": [
                    {
                        "requestId": sample["requestId"],
                        "segmentId": sample["segmentId"],
                        "state": sample["state"],
                        "draft": sample["draft"] or sample["provisional"],
                        "draftState": sample["draftState"],
                        "provider": sample["provider"],
                        "t0Source": sample["t0Source"],
                        "speechEndToDisplayMs": self._diff(sample["t7Wall"], sample["t0Wall"]),
                        "asrFinalToDisplayMs": self._diff(sample["t7Wall"], sample["t2Wall"]),
                        "firstTokenMs": self._diff(
                            sample["t5Mono"] if sample["t5Mono"] is not None else sample["t5Wall"],
                            sample["t4Mono"] if sample["t4Mono"] is not None else sample["t4Wall"],
                        ),
                    }
                    for sample in samples[-10:]
                ],
            }
        )
        if by_provider:
            overall["byProvider"] = by_provider
        return overall

    def clear(self) -> int:
        count = len(self._samples)
        self._samples.clear()
        self._by_segment.clear()
        self._by_question.clear()
        self._by_request.clear()
        self._segment_keys.clear()
        self._question_keys.clear()
        self._request_keys.clear()
        self._duplicate_requests = 0
        return count
