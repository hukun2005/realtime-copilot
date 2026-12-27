"""V2.1.1：端到端延迟追踪（T0–T7），有界样本，不伪造真实环境数据。

时间戳定义：

- T0：面试官最后一帧有效语音结束（由 T1 - end_silence_ms 估算）；
- T1：VAD 判定语音结束（SpeechSegment.created_at）；
- T2：ASR Final 到达（AsrManager 接受 final 时）；
- T3：问题识别完成（QuestionEngine.ingest_final 返回问题）；
- T4：Answer Runtime 开始生成（task.started_at）；
- T5：DeepSeek 首 Token 到达（首个有效 delta）；
- T6：Electron 收到首个回答事件（桌面端上报 wall clock ms）；
- T7：悬浮窗实际显示第一段可读答案（桌面端上报 wall clock ms）。

所有样本使用有界 deque（默认 200 条），不随会话无限增长。
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any

from .latency import percentile


class EndToEndLatencyTracker:
    def __init__(self, *, max_samples: int = 200) -> None:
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
            "state": "open",
            "draft": False,
            "provisional": False,
            "t0Wall": None,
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
    ) -> None:
        sample = self._for_segment(segment_id)
        if source:
            sample["source"] = source
        t1_mono = (vad_end_monotonic if vad_end_monotonic is not None else time.monotonic()) * 1000.0
        t1_wall = time.time() * 1000.0
        sample["t1Mono"] = t1_mono
        sample["t1Wall"] = t1_wall
        sample["t0Wall"] = t1_wall - max(0.0, float(end_silence_ms))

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
    ) -> None:
        sample = self._by_segment.get(segment_id) if segment_id else None
        if sample is None:
            sample = self._by_question.get(question_id)
        if sample is None:
            sample = self._new(segment_id=segment_id)
        elif sample.get("requestId") and sample["requestId"] != request_id:
            # 临时草稿被 Final 替换：为新请求创建独立样本，继承 T0–T3。
            previous = sample
            sample = self._new(segment_id=previous["segmentId"], source=previous["source"])
            for key in ("t0Wall", "t1Mono", "t1Wall", "t2Mono", "t2Wall", "t3Mono", "t3Wall"):
                sample[key] = previous.get(key)
        if segment_id:
            self._remember(self._by_segment, self._segment_keys, segment_id, sample)
        sample["questionId"] = question_id
        if sample.get("t2Wall") is None:
            # Final 尚未到达就开始了生成：说明这是 Partial 提前创建的临时草稿。
            sample["provisional"] = True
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
        if draft:
            sample["draft"] = True

    def mark_client(self, request_id: str, *, received_at_ms: float, displayed_at_ms: float) -> bool:
        sample = self._by_request.get(request_id)
        if sample is None:
            return False
        sample["t6Wall"] = received_at_ms
        sample["t7Wall"] = max(received_at_ms, displayed_at_ms)
        return True

    @staticmethod
    def _diff(later: float | None, earlier: float | None) -> float | None:
        if later is None or earlier is None:
            return None
        return round(max(0.0, later - earlier), 1)

    def metrics(self) -> dict[str, Any]:
        samples = list(self._samples)
        speech_to_display: list[float] = []
        final_to_display: list[float] = []
        first_token: list[float] = []
        final_to_detection: list[float] = []
        detection_to_runtime: list[float] = []
        runtime_to_token: list[float] = []
        token_to_client: list[float] = []
        client_to_display: list[float] = []
        pending_display = 0
        draft_samples = 0
        for sample in samples:
            if sample["draft"] or sample["provisional"]:
                draft_samples += 1
            if sample["t4Mono"] is not None and sample["t5Mono"] is not None:
                value = self._diff(sample["t5Mono"], sample["t4Mono"])
                if value is not None:
                    first_token.append(value)
            if sample["t5Wall"] is not None and sample["t4Wall"] is not None:
                value = self._diff(sample["t5Wall"], sample["t4Wall"])
                if value is not None:
                    runtime_to_token.append(value)
            if sample["provisional"]:
                continue
            if sample["t2Wall"] is not None and sample["t3Wall"] is not None:
                value = self._diff(sample["t3Wall"], sample["t2Wall"])
                if value is not None:
                    final_to_detection.append(value)
            if sample["t3Wall"] is not None and sample["t4Wall"] is not None:
                value = self._diff(sample["t4Wall"], sample["t3Wall"])
                if value is not None:
                    detection_to_runtime.append(value)
            if sample["t7Wall"] is not None:
                value = self._diff(sample["t7Wall"], sample["t2Wall"])
                if value is not None:
                    final_to_display.append(value)
                value = self._diff(sample["t7Wall"], sample["t0Wall"])
                if value is not None:
                    speech_to_display.append(value)
                if sample["t5Wall"] is not None:
                    value = self._diff(sample["t6Wall"], sample["t5Wall"])
                    if value is not None:
                        token_to_client.append(value)
                    value = self._diff(sample["t7Wall"], sample["t6Wall"])
                    if value is not None:
                        client_to_display.append(value)
            elif sample["state"] != "open":
                pending_display += 1

        def summary(values: list[float]) -> dict[str, float | None]:
            return {
                "samples": len(values),
                "p50Ms": round(percentile(values, 50), 1) if values else None,
                "p90Ms": round(percentile(values, 90), 1) if values else None,
                "p95Ms": round(percentile(values, 95), 1) if values else None,
            }

        return {
            "samples": len(samples),
            "withDisplay": len(final_to_display),
            "pendingDisplay": pending_display,
            "draftSamples": draft_samples,
            "oldAnswerOverwrites": self._overwrites,
            "speechEndToFirstDisplay": summary(speech_to_display),
            "asrFinalToFirstDisplay": summary(final_to_display),
            "firstToken": summary(first_token),
            "asrFinalToDetection": summary(final_to_detection),
            "detectionToRuntimeStart": summary(detection_to_runtime),
            "runtimeStartToFirstToken": summary(runtime_to_token),
            "firstTokenToClientReceive": summary(token_to_client),
            "clientReceiveToDisplay": summary(client_to_display),
            "recent": [
                {
                    "requestId": sample["requestId"],
                    "segmentId": sample["segmentId"],
                    "state": sample["state"],
                    "draft": sample["draft"] or sample["provisional"],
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

    def clear(self) -> int:
        count = len(self._samples)
        self._samples.clear()
        self._by_segment.clear()
        self._by_question.clear()
        self._by_request.clear()
        self._segment_keys.clear()
        self._question_keys.clear()
        self._request_keys.clear()
        return count
