"""V2.1 阶段六：长时间运行与资源治理压力测试（可复用核心 + 报告生成）。

说明：
- 本模块在单进程内模拟高频问题事件、答案任务、状态更新、多会话切换、取消/重新生成、
  Provider 超时、SQLite 锁竞争与连接/资源采样；不依赖真实 LLM/ASR Key。
- 真实 Electron/C# 实机内存与音频设备拔插、真实 Provider 超时等属于实机验收项，
  在报告中明确标记为 BLOCKED，不用本脚本结果冒充。
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import json
import os
import platform
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .answering import AnswerRuntime
from .detection import Question, QuestionState, QuestionTopic, QuestionType


def process_rss_mb() -> float:
    """当前进程 RSS（MB）；不可用时返回 0.0。"""
    try:
        import resource  # type: ignore[import-not-found]

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(usage / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)
    except Exception:
        pass
    try:
        if sys.platform == "win32":
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_ProcessMemoryCounters),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            handle = kernel32.GetCurrentProcess()
            ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
            if ok:
                return round(counters.WorkingSetSize / (1024 * 1024), 1)
    except Exception:
        pass
    return 0.0


def _question(index: int) -> Question:
    text = (
        f"压力测试问题 {index}：请解释超时重试与缓存一致性的处理方式？"
        if index % 11 == 0
        else f"压力测试问题 {index}：请解释 Redis 缓存穿透的处理方式？"
    )
    return Question(
        id=f"q_stress_{index:08d}",
        text=text,
        normalized_text=text,
        question_type=QuestionType.TECHNICAL,
        confidence=0.9,
        source="loopback",
        segment_id=f"seg_stress_{index:08d}",
        state=QuestionState.CONFIRMED,
        topic=QuestionTopic.TECHNICAL_KNOWLEDGE.value,
        topic_confidence=0.9,
    )


class StressProvider:
    """确定性模拟 Provider：短流式输出；含“超时”字样的问题抛 TimeoutError 模拟异常。"""

    def __init__(self, *, chunk_delay: float = 0.0005) -> None:
        self.chunk_delay = chunk_delay
        self.calls = 0

    async def stream(self, *, question: Question, context: Any):
        self.calls += 1
        if "超时" in question.text:
            await asyncio.sleep(0)
            raise TimeoutError("simulated provider timeout")
        for chunk in ("结论：", "使用缓存空值 + 布隆过滤器", "并结合互斥重建。"):
            if self.chunk_delay > 0:
                await asyncio.sleep(self.chunk_delay)
            yield chunk


@dataclass
class StressConfig:
    duration_seconds: float = 5.0
    min_questions: int = 0
    questions_per_minute: int = 120
    sessions: int = 6
    runtime_max_sessions: int = 4
    state_updates: int = 10_000
    sample_interval_seconds: float = 5.0
    output: str | None = None
    chunk_delay: float = 0.0005
    cancel_every: int = 13
    regenerate_every: int = 17
    release_every: int = 50


@dataclass
class StressReport:
    config: dict[str, Any]
    environment: dict[str, Any]
    duration_seconds: float
    totals: dict[str, int]
    metrics: dict[str, Any]
    bounds: dict[str, Any]
    memory: dict[str, Any]
    sqlite: dict[str, Any]
    samples: list[dict[str, Any]] = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=dict)
    blocked: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(self.checks.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "config": self.config,
            "environment": self.environment,
            "durationSeconds": round(self.duration_seconds, 3),
            "totals": self.totals,
            "metrics": self.metrics,
            "bounds": self.bounds,
            "memory": self.memory,
            "sqlite": self.sqlite,
            "samples": self.samples,
            "checks": self.checks,
            "passed": self.passed,
            "blocked": self.blocked,
        }


async def _sample_resources(
    runtime: AnswerRuntime,
    counters: dict[str, int],
    sqlite_state: dict[str, Any],
    elapsed: float,
    cpu_start: float,
) -> dict[str, Any]:
    metrics = runtime.metrics()
    sample = {
        "elapsedSeconds": round(elapsed, 2),
        "rssMb": process_rss_mb(),
        "cpuSeconds": round(time.process_time() - cpu_start, 3),
        "trackedTasks": metrics["trackedTasks"],
        "trackedSessions": metrics["trackedSessions"],
        "historySessions": metrics["historySessions"],
        "firstTokenSamples": metrics["firstTokenSamples"],
        "cancelSamples": metrics["cancelSamples"],
        "submitted": metrics["submitted"],
        "activeAnswers": max(0, counters["started"] - counters["completed"] - counters["cancelled"] - counters["failed"]),
        "sqliteRows": sqlite_state.get("rows", 0),
    }
    return sample


async def run_stress(
    config: StressConfig | None = None,
    *,
    publish: Callable[[Any], Any] | None = None,
) -> StressReport:
    cfg = config or StressConfig()
    counters: dict[str, int] = {
        "started": 0,
        "delta": 0,
        "completed": 0,
        "cancelled": 0,
        "failed": 0,
        "stateUpdates": 0,
        "sqliteWrites": 0,
        "sqliteLockContention": 0,
    }

    async def default_publish(event: Any) -> None:
        kind = getattr(event, "type", "")
        if kind == "answer.started":
            counters["started"] += 1
        elif kind == "answer.delta":
            counters["delta"] += 1
        elif kind == "answer.completed":
            counters["completed"] += 1
        elif kind == "answer.cancelled":
            counters["cancelled"] += 1
        elif kind == "answer.failed":
            counters["failed"] += 1
        if publish is not None:
            result = publish(event)
            if asyncio.iscoroutine(result):
                await result

    provider = StressProvider(chunk_delay=cfg.chunk_delay)
    runtime = AnswerRuntime(
        provider=provider,
        publish=default_publish,
        max_sessions=cfg.runtime_max_sessions,
        stats_window=200,
        dedupe_window_seconds=0.0,
    )

    # SQLite 压力：WAL + 写入/清理 + 一次锁竞争模拟（独立临时库，不触碰用户数据）
    temp_dir = tempfile.mkdtemp(prefix="copilot-stress-")
    db_path = Path(temp_dir) / "stress.db"
    conn = sqlite3.connect(db_path, timeout=0.05)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT)")
    conn.commit()
    sqlite_state: dict[str, Any] = {"ok": True, "writes": 0, "rows": 0, "lockContention": 0, "wal": True}

    def sqlite_step(index: int, *, probe_lock: bool) -> None:
        try:
            if probe_lock:
                blocker = sqlite3.connect(db_path, timeout=0.05, isolation_level=None)
                try:
                    blocker.execute("BEGIN IMMEDIATE")
                    blocker.execute("INSERT INTO events (ts, kind) VALUES (?, ?)", (time.time(), "lock"))
                    try:
                        conn.execute("INSERT INTO events (ts, kind) VALUES (?, ?)", (time.time(), "blocked"))
                        conn.commit()
                    except sqlite3.OperationalError:
                        sqlite_state["lockContention"] += 1
                        counters["sqliteLockContention"] += 1
                finally:
                    blocker.execute("ROLLBACK")
                    blocker.close()
            conn.execute("INSERT INTO events (ts, kind) VALUES (?, ?)", (time.time(), f"q{index % 100}"))
            conn.execute("DELETE FROM events WHERE id < (SELECT MAX(id) - 200 FROM events)")
            conn.commit()
            counters["sqliteWrites"] += 1
            sqlite_state["writes"] = counters["sqliteWrites"]
            row = conn.execute("SELECT COUNT(*) FROM events").fetchone()
            sqlite_state["rows"] = int(row[0]) if row else 0
        except sqlite3.OperationalError:
            sqlite_state["ok"] = False

    session_ids = [f"sess_stress_{index:04d}" for index in range(max(1, cfg.sessions))]
    active_requests: list[str] = []
    samples: list[dict[str, Any]] = []
    cpu_start = time.process_time()
    wall_start = time.monotonic()
    deadline = wall_start + max(0.0, cfg.duration_seconds)
    planned = max(cfg.min_questions, int(cfg.questions_per_minute * max(cfg.duration_seconds, 0.0) / 60.0))
    state_updates_done = 0
    state_per_question = (
        max(1, (cfg.state_updates + max(1, planned) - 1) // max(1, planned)) if planned > 0 else 0
    )
    sample_interval = max(0.05, cfg.sample_interval_seconds)
    last_sample = wall_start
    index = 0
    paced = cfg.duration_seconds > 0 and cfg.questions_per_minute > 0
    interval = 60.0 / cfg.questions_per_minute if cfg.questions_per_minute > 0 else 0.0
    next_submit_at = wall_start

    try:
        while True:
            now = time.monotonic()
            reached_time = now >= deadline
            reached_questions = index >= planned
            if reached_time and reached_questions:
                break
            if reached_time and index < cfg.min_questions:
                pass  # 继续补足最少问题数
            elif reached_time:
                break
            # 有时长目标时：按 questions_per_minute 节流，完成计划问题数即结束，避免空转刷爆事件数。
            if paced and planned > 0 and index >= planned:
                break
            # 1) 状态更新（模拟桌面端快照/指标读取，验证无界增长）
            for _ in range(state_per_question):
                if state_updates_done >= cfg.state_updates:
                    break
                _ = runtime.metrics()
                _ = runtime.history(session_ids[index % len(session_ids)], limit=5)
                state_updates_done += 1
                counters["stateUpdates"] = state_updates_done

            # 2) 提交问题（多会话轮转）
            session = session_ids[index % len(session_ids)]
            request_id = await runtime.submit_question(_question(index), session_id=session, dedupe=True)
            active_requests.append(request_id)
            if len(active_requests) > 32:
                active_requests = active_requests[-32:]

            # 3) 取消 / 重新生成 / 会话释放等异常与竞争场景
            if cfg.cancel_every > 0 and index > 0 and index % cfg.cancel_every == 0:
                await runtime.cancel(request_id, reason="stress_cancel")
            if cfg.regenerate_every > 0 and index > 0 and index % cfg.regenerate_every == 0 and active_requests:
                previous = active_requests[-2]
                regenerated = await runtime.regenerate(previous)
                if regenerated:
                    active_requests.append(regenerated)
            if cfg.release_every > 0 and index > 0 and index % cfg.release_every == 0:
                old_session = session_ids[(index + 1) % len(session_ids)]
                if old_session != session:
                    await runtime.release_session(old_session)

            # 4) SQLite 写入与周期性锁竞争探测
            sqlite_step(index, probe_lock=index == 1)

            index += 1
            now = time.monotonic()
            if now - last_sample >= sample_interval:
                samples.append(
                    await _sample_resources(runtime, counters, sqlite_state, now - wall_start, cpu_start)
                )
                last_sample = now
            # 让出事件循环，推进流式生成/取消；有时长目标时按计划间隔节流。
            if paced and interval > 0:
                next_submit_at += interval
                remaining = next_submit_at - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(min(remaining, interval))
                else:
                    await asyncio.sleep(0)
            else:
                await asyncio.sleep(0)
    finally:
        # 等待在途任务结束（含取消/失败），再关闭运行时
        drain_deadline = time.monotonic() + 10.0
        while time.monotonic() < drain_deadline:
            active = counters["started"] - counters["completed"] - counters["cancelled"] - counters["failed"]
            if active <= 0:
                break
            await asyncio.sleep(0.01)
        await runtime.close()
        runtime.cleanup(keep=20)
        gc.collect()
        conn.close()
        shutil.rmtree(temp_dir, ignore_errors=True)

    wall_end = time.monotonic()
    final_sample = await _sample_resources(runtime, counters, sqlite_state, wall_end - wall_start, cpu_start)
    samples.append(final_sample)
    metrics = runtime.metrics()

    rss_values = [item["rssMb"] for item in samples if item["rssMb"] > 0]
    baseline = rss_values[0] if rss_values else 0.0
    final_rss = rss_values[-1] if rss_values else 0.0
    peak_rss = max(rss_values) if rss_values else 0.0
    growth = round(final_rss - baseline, 1)

    bounds = {
        "trackedTasks": metrics["trackedTasks"],
        "trackedTasksLimit": 20 + cfg.runtime_max_sessions,
        "trackedSessions": metrics["trackedSessions"],
        "sessionsLimit": cfg.runtime_max_sessions,
        "historySessions": metrics["historySessions"],
        "firstTokenSamples": metrics["firstTokenSamples"],
        "firstTokenCapacity": metrics["firstTokenCapacity"],
        "cancelSamples": metrics["cancelSamples"],
        "cancelCapacity": metrics["cancelCapacity"],
        "questionRequests": len(runtime._question_requests),
        "handles": len(runtime._handles),
    }
    checks = {
        "trackedTasksBounded": metrics["trackedTasks"] <= 20 + cfg.runtime_max_sessions,
        "trackedSessionsBounded": metrics["trackedSessions"] <= cfg.runtime_max_sessions,
        "historySessionsBounded": metrics["historySessions"] <= cfg.runtime_max_sessions,
        "firstTokenStatsBounded": metrics["firstTokenSamples"] <= metrics["firstTokenCapacity"],
        "cancelStatsBounded": metrics["cancelSamples"] <= metrics["cancelCapacity"],
        "noOldAnswerOverwrite": metrics["oldAnswerOverwrites"] == 0,
        "noLingeringHandles": len(runtime._handles) == 0,
        "sqliteOk": bool(sqlite_state["ok"]),
        "memoryGrowthWithinBaseline": growth <= 120.0 or final_rss == 0.0,
    }

    report = StressReport(
        config={
            "durationSeconds": cfg.duration_seconds,
            "minQuestions": cfg.min_questions,
            "questionsPerMinute": cfg.questions_per_minute,
            "sessions": cfg.sessions,
            "runtimeMaxSessions": cfg.runtime_max_sessions,
            "stateUpdates": cfg.state_updates,
            "sampleIntervalSeconds": cfg.sample_interval_seconds,
            "questionsSubmitted": index,
        },
        environment={
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpuCount": os.cpu_count(),
            "provider": "StressProvider(simulated)",
            "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
        duration_seconds=wall_end - wall_start,
        totals={
            "questionsSubmitted": index,
            "providerCalls": provider.calls,
            "stateUpdates": state_updates_done,
            "sqliteWrites": counters["sqliteWrites"],
            "sqliteLockContention": counters["sqliteLockContention"],
            "eventsStarted": counters["started"],
            "eventsDelta": counters["delta"],
            "eventsCompleted": counters["completed"],
            "eventsCancelled": counters["cancelled"],
            "eventsFailed": counters["failed"],
        },
        metrics=metrics,
        bounds=bounds,
        memory={
            "baselineRssMb": baseline,
            "finalRssMb": final_rss,
            "peakRssMb": peak_rss,
            "growthMb": growth,
            "note": "RSS 包含 Python 分配器缓存与 tracemalloc 未启用时的对象缓存；判定结合 trackedTasks/sessions/统计容量等有界结构。",
        },
        sqlite=sqlite_state,
        samples=samples,
        checks=checks,
        blocked=[
            "真实 Electron 主/渲染进程内存与 C# Sidecar 内存：需实机运行（BLOCKED）",
            "音频设备热插拔 / 网络断开 / Sidecar 意外退出：需实机（BLOCKED）",
            "真实 LLM/ASR Provider 超时与真实面试会话：需真实 Key（BLOCKED）",
        ],
    )
    if cfg.output:
        payload = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
        output_path = Path(cfg.output)

        def _write() -> None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(payload, encoding="utf-8")

        await asyncio.to_thread(_write)
    return report
