"""V2.2 截图问答链路 T0–T7 性能统计（独立于语音队列，不使用 Mock 延迟冒充真实模型延迟）。

时间点定义：
- T0 快捷键/用户触发截图
- T1 截图采集完成
- T2 图片预处理完成（进入 Core 识别前）
- T3 OCR/Vision 首次识别结果（OCR 有耗时按 OCR 耗时估算，否则等于识别完成）
- T4 结构化问题完成
- T5 模型首个有效回答片段（首 Token）
- T6 首段答案在桌面实际显示（由桌面端上报 displayedAtMs）
- T7 完整答案生成完成（Core 完成事件）

所有样本只保留时间、状态、provider/model 与耗时分项，不保存截图内容、题目文本、回答或密钥。
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any

from ..evaluation.latency import percentile


class ScreenshotLatencyTracker:
    def __init__(
        self,
        *,
        max_samples: int = 200,
        environment: str = "local",
        wall_clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._max_samples = max(1, max_samples)
        self._environment = environment
        self._wall_clock_ms = wall_clock_ms or (lambda: int(time.time() * 1000))
        self._samples: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._order: deque[str] = deque()

    def clear(self) -> None:
        self._samples.clear()
        self._order.clear()

    def _now(self) -> int:
        return int(self._wall_clock_ms())

    def ensure(self, request_id: str, *, mode: str = "region") -> dict[str, Any]:
        sample = self._samples.get(request_id)
        if sample is not None:
            return sample
        sample: dict[str, Any] = {
            "requestId": request_id,
            "mode": mode,
            "state": "running",
            "createdAt": self._now(),
            "t0": None,
            "t1": None,
            "t2": None,
            "t3": None,
            "t4": None,
            "t5": None,
            "t6": None,
            "t7": None,
            "ocrMs": None,
            "visionMs": None,
            "deepseekFirstTokenMs": None,
            "firstDisplayMs": None,
            "completeMs": None,
            "endToEndMs": None,
            "provider": None,
            "model": None,
            "errorCode": None,
            "_answerStartedMono": None,
            "_answerStartedAt": None,
        }
        self._samples[request_id] = sample
        self._order.append(request_id)
        self._evict()
        return sample

    def _evict(self) -> None:
        while len(self._order) > self._max_samples:
            victim = next(
                (rid for rid in self._order if self._samples.get(rid, {}).get("state") != "running"),
                None,
            )
            if victim is None:
                victim = self._order[0]
            self._order.remove(victim)
            self._samples.pop(victim, None)

    def mark_triggered(self, request_id: str, at_ms: int | None = None, *, mode: str = "region") -> None:
        sample = self.ensure(request_id, mode=mode)
        sample["t0"] = self._now() if at_ms is None else int(at_ms)
        if mode:
            sample["mode"] = mode

    def mark_captured(self, request_id: str, at_ms: int | None = None) -> None:
        sample = self.ensure(request_id)
        sample["t1"] = self._now() if at_ms is None else int(at_ms)

    def mark_preprocessing_done(self, request_id: str, at_ms: int | None = None) -> None:
        sample = self.ensure(request_id)
        sample["t2"] = self._now() if at_ms is None else int(at_ms)

    def mark_recognition(
        self,
        request_id: str,
        *,
        at_ms: int | None = None,
        first_result_at_ms: int | None = None,
        ocr_ms: float | None = None,
        vision_ms: float | None = None,
    ) -> None:
        sample = self.ensure(request_id)
        finished = self._now() if at_ms is None else int(at_ms)
        sample["t4"] = finished
        if first_result_at_ms is not None:
            sample["t3"] = int(first_result_at_ms)
        elif ocr_ms is not None and isinstance(sample.get("t2"), int):
            sample["t3"] = min(finished, int(sample["t2"]) + round(max(0.0, float(ocr_ms))))
        else:
            sample["t3"] = finished
        if ocr_ms is not None:
            sample["ocrMs"] = round(max(0.0, float(ocr_ms)), 2)
        if vision_ms is not None:
            sample["visionMs"] = round(max(0.0, float(vision_ms)), 2)

    def mark_answer_started(
        self,
        request_id: str,
        *,
        at_ms: int | None = None,
        mono: float | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        sample = self.ensure(request_id)
        sample["_answerStartedAt"] = self._now() if at_ms is None else int(at_ms)
        sample["_answerStartedMono"] = time.monotonic() if mono is None else float(mono)
        if provider:
            sample["provider"] = provider[:64]
        if model:
            sample["model"] = model[:128]

    def mark_first_token(
        self,
        request_id: str,
        *,
        at_ms: int | None = None,
        mono: float | None = None,
    ) -> None:
        sample = self._samples.get(request_id)
        if sample is None or sample.get("t5") is not None:
            return
        now_ms = self._now() if at_ms is None else int(at_ms)
        sample["t5"] = now_ms
        started_mono = sample.get("_answerStartedMono")
        now_mono = time.monotonic() if mono is None else float(mono)
        if isinstance(started_mono, (int, float)) and now_mono >= started_mono:
            sample["deepseekFirstTokenMs"] = round((now_mono - started_mono) * 1000.0, 2)
        else:
            started_at = sample.get("_answerStartedAt")
            if isinstance(started_at, int):
                sample["deepseekFirstTokenMs"] = round(max(0, now_ms - started_at), 2)

    def mark_client(
        self,
        request_id: str,
        *,
        received_at_ms: float | None = None,
        displayed_at_ms: float | None = None,
    ) -> bool:
        sample = self._samples.get(request_id)
        if sample is None:
            return False
        displayed = displayed_at_ms if displayed_at_ms is not None else received_at_ms
        if displayed is None:
            return False
        t6 = int(displayed)
        sample["t6"] = t6
        t4 = sample.get("t4")
        if isinstance(t4, int):
            sample["firstDisplayMs"] = round(max(0, t6 - t4), 2)
        t5 = sample.get("t5")
        if isinstance(t5, int):
            sample["firstSegmentAfterTokenMs"] = round(max(0, t6 - t5), 2)
        if received_at_ms is not None:
            sample["firstSegmentReceivedAt"] = int(received_at_ms)
        return True

    def mark_completed(self, request_id: str, at_ms: int | None = None) -> None:
        self._finish(request_id, "completed", at_ms)

    def mark_cancelled(self, request_id: str, at_ms: int | None = None) -> None:
        self._finish(request_id, "cancelled", at_ms)

    def mark_failed(self, request_id: str, code: str = "failed", at_ms: int | None = None) -> None:
        self._finish(request_id, "failed", at_ms, error_code=code)

    def mark_timeout(self, request_id: str, at_ms: int | None = None) -> None:
        self._finish(request_id, "timeout", at_ms, error_code="timeout")

    def _finish(self, request_id: str, state: str, at_ms: int | None, *, error_code: str | None = None) -> None:
        sample = self._samples.get(request_id)
        if sample is None:
            return
        finished = self._now() if at_ms is None else int(at_ms)
        sample["state"] = state
        if error_code is not None:
            sample["errorCode"] = error_code[:64]
        sample["t7"] = finished
        t4 = sample.get("t4")
        t0 = sample.get("t0")
        if isinstance(t4, int):
            sample["completeMs"] = round(max(0, finished - t4), 2)
        elif isinstance(sample.get("t2"), int):
            sample["completeMs"] = round(max(0, finished - int(sample["t2"])), 2)
        if isinstance(t0, int):
            sample["endToEndMs"] = round(max(0, finished - t0), 2)
        sample["_answerStartedMono"] = None

    def status(self, request_id: str) -> dict[str, Any] | None:
        sample = self._samples.get(request_id)
        return _public_sample(sample) if sample is not None else None

    def metrics(self) -> dict[str, Any]:
        samples = [sample for sample in self._samples.values()]
        states: dict[str, int] = {}
        by_model: dict[str, dict[str, Any]] = {}
        for sample in samples:
            states[sample["state"]] = states.get(sample["state"], 0) + 1
            key = str(sample.get("model") or "unspecified")
            bucket = by_model.setdefault(key, {"count": 0, "completeMs": [], "deepseekFirstTokenMs": []})
            bucket["count"] += 1
            for field in ("completeMs", "deepseekFirstTokenMs"):
                value = sample.get(field)
                if isinstance(value, (int, float)):
                    bucket[field].append(float(value))
            if len(by_model) > 20:
                for extra in list(by_model)[20:]:
                    by_model.pop(extra, None)
        return {
            "environment": self._environment,
            "maxSamples": self._max_samples,
            "sampleCount": len(samples),
            "activeCount": sum(1 for sample in samples if sample["state"] == "running"),
            "states": states,
            "durations": {
                "ocrMs": _aggregate(samples, "ocrMs"),
                "visionMs": _aggregate(samples, "visionMs"),
                "deepseekFirstTokenMs": _aggregate(samples, "deepseekFirstTokenMs"),
                "firstDisplayMs": _aggregate(samples, "firstDisplayMs"),
                "firstSegmentAfterTokenMs": _aggregate(samples, "firstSegmentAfterTokenMs"),
                "completeMs": _aggregate(samples, "completeMs"),
                "endToEndMs": _aggregate(samples, "endToEndMs"),
            },
            "byModel": {
                model: {
                    "count": bucket["count"],
                    "avgCompleteMs": _avg(bucket["completeMs"]),
                    "avgDeepseekFirstTokenMs": _avg(bucket["deepseekFirstTokenMs"]),
                }
                for model, bucket in by_model.items()
            },
            "note": "OCR/Vision/DeepSeek/显示耗时分别统计；真实环境与 Mock 数据不可混用。",
        }


def _public_sample(sample: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in sample.items() if not key.startswith("_")}


def _aggregate(samples: list[dict[str, Any]], field: str) -> dict[str, Any]:
    values = sorted(float(sample[field]) for sample in samples if isinstance(sample.get(field), (int, float)))
    if not values:
        return {"count": 0, "avg": None, "p50": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "avg": round(sum(values) / len(values), 2),
        "p50": round(percentile(values, 50), 2),
        "p95": round(percentile(values, 95), 2),
        "max": round(values[-1], 2),
    }


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None
