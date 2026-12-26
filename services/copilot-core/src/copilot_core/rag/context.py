"""RI-5 / V2：项目证据 + 通用技术知识的 RAG 上下文（Hybrid 检索 + 来源溯源）。

- 优先使用 ``KnowledgeStore.search_hybrid``；旧 Store 无该方法时回退 ``search``。
- 证据按来源打标：简历 → ``[简历]``，代码/分析 → ``[代码推断]``，通用知识不加前缀。
- 每条引用带 provenance / score / confidence，低相关结果在检索阶段被过滤。
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field

from ..detection import AnswerContext, Question
from ..knowledge import KnowledgeStore

PROJECT_SOURCES = {"resume", "repository", "analysis"}
_PROVENANCE_BY_SOURCE = {
    "resume": "resume",
    "repository": "code_inferred",
    "analysis": "code_inferred",
    "technical": "technical",
}
_PROVENANCE_PREFIX = {
    "resume": "[简历] ",
    "code_inferred": "[代码推断] ",
    "technical": "",
}


@dataclass
class RagContext:
    project_evidence: list[str] = field(default_factory=list)
    technical_knowledge: list[str] = field(default_factory=list)
    citations: list[dict[str, object]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    confidence: float = 0.0


def _search(
    store: KnowledgeStore,
    query: str,
    *,
    limit: int,
    project_id: str | None = None,
    source_type: str | None = None,
) -> list[dict[str, object]]:
    hybrid = getattr(store, "search_hybrid", None)
    if callable(hybrid):
        return hybrid(query, limit=limit, project_id=project_id, source_type=source_type)
    return store.search(query, limit=limit, project_id=project_id, source_type=source_type)


def build_rag_context(
    *,
    query: str,
    store: KnowledgeStore,
    project_id: str | None = None,
    limit: int = 6,
    max_evidence_chars: int = 3000,
) -> RagContext:
    hits = _search(store, query, limit=limit, project_id=project_id)
    if project_id:
        hits += _search(store, query, limit=limit, source_type="technical")
    # 合并两路检索结果时按得分排序，避免“技术知识总是排在项目证据之后”造成引用偏差。
    with contextlib.suppress(TypeError, ValueError):
        hits = sorted(hits, key=lambda hit: -float(hit.get("score") or 0.0))
    seen: set[str] = set()
    seen_content: set[str] = set()
    context = RagContext()
    used = 0
    scores: list[float] = []
    for hit in hits:
        chunk_id = str(hit["chunk_id"])
        if chunk_id in seen:
            continue
        seen.add(chunk_id)
        source = str(hit["source_type"])
        content = str(hit["content"])[:1200]
        if used + len(content) > max_evidence_chars:
            break
        provenance = _PROVENANCE_BY_SOURCE.get(source, "technical")
        score = float(hit.get("score") or 0.0)
        confidence = str(hit.get("confidence") or ("high" if score >= 0.6 else "medium" if score >= 0.3 else "low"))
        if source == "technical":
            content_key = " ".join(content.split()).lower()
            if content_key in seen_content:
                continue
            seen_content.add(content_key)
            context.technical_knowledge.append(content)
        elif source in PROJECT_SOURCES:
            content_key = " ".join(content.split()).lower()
            if content_key in seen_content:
                continue
            seen_content.add(content_key)
            citation = {
                "chunk_id": chunk_id,
                "source_type": source,
                "provenance": provenance,
                "repository_id": hit.get("repository_id") or "",
                "commit_sha": hit.get("commit_sha") or "",
                "file_path": hit.get("file_path") or "",
                "start_line": int(hit.get("start_line") or 0),
                "end_line": int(hit.get("end_line") or 0),
                "symbol_name": hit.get("symbol_name") or "",
                "score": score,
                "confidence": confidence,
            }
            context.project_evidence.append(_evidence_text(hit, provenance))
            context.citations.append(citation)
            used += len(content)
        else:
            continue
        scores.append(score)
    if scores:
        context.confidence = round(sum(scores) / len(scores), 3)
    if not context.project_evidence:
        context.missing.append("project_evidence")
    if not context.technical_knowledge:
        context.missing.append("technical_knowledge")
    return context


def rag_answer_context(
    *,
    question: Question,
    rag: RagContext,
    selected_projects: list[str] | None = None,
) -> AnswerContext:
    return AnswerContext(
        question_id=question.id,
        question_text=question.text,
        question_type=question.question_type,
        selected_projects=tuple(selected_projects or ()),
        project_evidence=tuple(rag.project_evidence),
        technical_knowledge=tuple(rag.technical_knowledge),
        citations=tuple(rag.citations),
        missing=tuple(rag.missing),
    )


def _evidence_text(hit: dict[str, object], provenance: str = "resume") -> str:
    location = ""
    if hit.get("file_path"):
        location = f"{hit['file_path']}:{hit.get('start_line')}-{hit.get('end_line')}"
    symbol = str(hit.get("symbol_name") or "")
    prefix = f"[{location}] " if location else ""
    label = _PROVENANCE_PREFIX.get(provenance, "")
    return f"{label}{prefix}{symbol}: {hit.get('content')}"[:1200]
