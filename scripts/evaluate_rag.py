"""V2.1 RAG 检索评测 CLI（使用临时 SQLite 与评测语料，不触碰用户数据）。

示例：
    uv run python scripts/evaluate_rag.py --output evaluation/reports/rag-v2.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from copilot_core.evaluation import evaluate_store_rag, load_rag_cases, load_rag_corpus
from copilot_core.knowledge import KnowledgeStore
from copilot_core.storage import close, open_database


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="RealTime Copilot V2.1 RAG 检索评测")
    parser.add_argument("--dataset", default="evaluation/dataset/rag_v2.jsonl")
    parser.add_argument("--corpus", default="evaluation/dataset/rag_corpus_v2.json")
    parser.add_argument("--k", type=int, default=6)
    parser.add_argument("--output", default=None)
    return parser.parse_args(argv)


async def run(args: argparse.Namespace) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="copilot-rag-eval-") as directory:
        connection = open_database(Path(directory) / "rag_eval.db")
        try:
            store = KnowledgeStore(connection)
            added = load_rag_corpus(store, args.corpus)
            cases = load_rag_cases(args.dataset)
            report = evaluate_store_rag(store, cases, k=args.k)
            payload = {
                "dataset": args.dataset,
                "corpus": args.corpus,
                "corpusChunks": added,
                "cases": len(cases),
                **report.to_dict(),
            }
        finally:
            close(connection)
    if args.output:
        target = Path(args.output)

        def _write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        await asyncio.to_thread(_write)
    return payload


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    payload = asyncio.run(run(args))
    summary = {key: value for key, value in payload.items() if key != "results"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
