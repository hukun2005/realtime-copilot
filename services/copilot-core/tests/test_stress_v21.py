"""V2.1 阶段六：长时间运行与资源治理（CI 快速版 + 压力脚本核心校验）。"""

from __future__ import annotations

import asyncio
import json

from copilot_core.stress import StressConfig, process_rss_mb, run_stress


async def test_stress_runtime_bounded_structures_and_anomalies(tmp_path) -> None:
    output = tmp_path / "stress_report.json"
    config = StressConfig(
        duration_seconds=0.0,
        min_questions=180,
        sessions=6,
        runtime_max_sessions=4,
        state_updates=2000,
        sample_interval_seconds=0.1,
        output=str(output),
        chunk_delay=0.0,
        cancel_every=13,
        regenerate_every=17,
        release_every=50,
    )
    report = await run_stress(config)
    data = report.to_dict()

    assert data["totals"]["questionsSubmitted"] == 180
    assert data["totals"]["stateUpdates"] == 2000
    assert data["totals"]["sqliteWrites"] == 180
    # 模拟的 Provider 超时（每 11 题）进入 failed，而不是崩溃或悬挂
    assert data["totals"]["eventsFailed"] >= 10
    assert data["totals"]["eventsCancelled"] >= 1
    assert data["totals"]["sqliteLockContention"] >= 1

    # 有界结构与生命周期
    assert data["bounds"]["trackedTasks"] <= 20 + 4
    assert data["bounds"]["trackedSessions"] <= 4
    assert data["bounds"]["historySessions"] <= 4
    assert data["bounds"]["firstTokenSamples"] <= data["bounds"]["firstTokenCapacity"]
    assert data["bounds"]["cancelSamples"] <= data["bounds"]["cancelCapacity"]
    assert data["bounds"]["handles"] == 0
    assert data["metrics"]["oldAnswerOverwrites"] == 0
    assert data["checks"]["noLingeringHandles"] is True
    assert data["checks"]["sqliteOk"] is True
    assert report.passed is True
    assert len(data["samples"]) >= 2

    # 报告可落盘且包含 BLOCKED 声明（不把模拟结果冒充实机结果）
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["passed"] is True
    assert saved["environment"]["provider"].startswith("StressProvider")
    assert any("BLOCKED" in item for item in saved["blocked"])


def test_process_rss_available_on_windows() -> None:
    rss = process_rss_mb()
    if rss > 0:
        assert rss < 4096  # 正常测试进程 RSS 上限
    else:
        # 非 Windows/受限环境允许不可用，但函数不得抛异常
        assert rss == 0.0


async def test_stress_report_bounds_after_cleanup() -> None:
    # 高并发取消 + 重新生成：确保 cleanup 不误删当前任务映射，且结束后无残留句柄
    config = StressConfig(
        duration_seconds=0.0,
        min_questions=60,
        sessions=3,
        runtime_max_sessions=3,
        state_updates=100,
        sample_interval_seconds=10.0,
        chunk_delay=0.0,
        cancel_every=3,
        regenerate_every=5,
        release_every=7,
    )
    report = await run_stress(config)
    assert report.metrics["trackedTasks"] <= 23
    assert report.metrics["oldAnswerOverwrites"] == 0
    assert report.bounds["handles"] == 0
    assert report.checks["trackedTasksBounded"] is True


def test_stress_script_help() -> None:
    # 脚本 CLI 可正常解析参数（不实际运行长压测）
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[3] / "scripts" / "stress_runtime.py"
    assert script.exists()
    spec = importlib.util.spec_from_file_location("stress_runtime_cli", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    args = module.parse_args(["--minutes", "30", "--state-updates", "10000"])
    assert args.minutes == 30.0
    assert args.state_updates == 10_000
    _ = asyncio  # 保持导入用于类型/文档一致性
