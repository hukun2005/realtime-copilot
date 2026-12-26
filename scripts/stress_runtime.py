"""V2.1 长时间运行压力测试 CLI。

示例：
    uv run python scripts/stress_runtime.py --minutes 30 --output docs/reports/stress_30m.json
    uv run python scripts/stress_runtime.py --seconds 5 --min-questions 200 --state-updates 2000
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from copilot_core.stress import StressConfig, run_stress


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="RealTime Copilot V2.1 运行时压力测试（模拟 Provider）")
    parser.add_argument("--minutes", type=float, default=0.0, help="持续时长（分钟），与 --seconds 二选一")
    parser.add_argument("--seconds", type=float, default=0.0, help="持续时长（秒）")
    parser.add_argument("--min-questions", type=int, default=0, help="至少提交的问题数")
    parser.add_argument("--questions-per-minute", type=int, default=120)
    parser.add_argument("--sessions", type=int, default=6)
    parser.add_argument("--runtime-max-sessions", type=int, default=4)
    parser.add_argument("--state-updates", type=int, default=10_000)
    parser.add_argument("--sample-interval", type=float, default=5.0)
    parser.add_argument("--output", type=str, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    duration = args.minutes * 60.0 if args.minutes > 0 else args.seconds
    config = StressConfig(
        duration_seconds=duration,
        min_questions=args.min_questions,
        questions_per_minute=args.questions_per_minute,
        sessions=args.sessions,
        runtime_max_sessions=args.runtime_max_sessions,
        state_updates=args.state_updates,
        sample_interval_seconds=args.sample_interval,
        output=args.output,
    )
    report = asyncio.run(run_stress(config))
    summary = {
        "passed": report.passed,
        "durationSeconds": round(report.duration_seconds, 2),
        "totals": report.totals,
        "memory": report.memory,
        "checks": report.checks,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.output:
        print(f"report written to {args.output}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
