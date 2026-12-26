"""V2.1 阶段七：RAG 检索评测（Recall@K / Precision@K / MRR / 证据相关性 / 错误证据率 / 无证据识别率）。

口径（写入文档，避免“漂亮分数”）：

- 仅对 ``expected_chunk_ids`` 非空的样本计算 Recall@K / Precision@K / MRR / 证据相关性 / 错误证据率；
- Recall@K = |expected ∩ topK| / |expected|；
- Precision@K = |expected ∩ topK| / K（标准 P@K，未返回满 K 条时仍以 K 为分母）；
- MRR = 首个相关证据排名倒数的平均值（无相关证据记 0）；
- 证据相关性 = 返回证据中属于 expected 的比例；错误证据率 = 1 - 证据相关性（返回了无关证据的比例）；
- 无证据识别率 = 在标记 ``no_evidence=True`` 的样本中，检索返回空证据的比例；
- K 由调用方指定（默认 6，与 RAG 上下文默认 limit 一致）。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..knowledge import KnowledgeChunk, KnowledgeStore


@dataclass(frozen=True)
class RagCase:
    case_id: str
    question: str
    category: str
    expected_chunk_ids: tuple[str, ...] = ()
    project_id: str | None = None
    no_evidence: bool = False


@dataclass(frozen=True)
class RagCaseResult:
    case_id: str
    category: str
    question: str
    retrieved: tuple[str, ...]
    expected: tuple[str, ...]
    recall: float
    precision: float
    reciprocal_rank: float
    relevant_retrieved: int
    returned: int
    no_evidence_correct: bool | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "caseId": self.case_id,
            "category": self.category,
            "question": self.question,
            "retrieved": list(self.retrieved),
            "expected": list(self.expected),
            "recall": round(self.recall, 4),
            "precision": round(self.precision, 4),
            "reciprocalRank": round(self.reciprocal_rank, 4),
            "relevantRetrieved": self.relevant_retrieved,
            "returned": self.returned,
            "noEvidenceCorrect": self.no_evidence_correct,
        }


@dataclass
class RagEvalReport:
    k: int
    evidence_cases: int
    no_evidence_cases: int
    recall_at_k: float
    precision_at_k: float
    mrr: float
    evidence_relevance: float
    wrong_evidence_rate: float
    no_evidence_recognition_rate: float
    results: list[RagCaseResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "evidenceCases": self.evidence_cases,
            "noEvidenceCases": self.no_evidence_cases,
            "recallAtK": round(self.recall_at_k, 4),
            "precisionAtK": round(self.precision_at_k, 4),
            "mrr": round(self.mrr, 4),
            "evidenceRelevance": round(self.evidence_relevance, 4),
            "wrongEvidenceRate": round(self.wrong_evidence_rate, 4),
            "noEvidenceRecognitionRate": round(self.no_evidence_recognition_rate, 4),
            "results": [item.to_dict() for item in self.results],
        }


def load_rag_cases(path: str | Path) -> list[RagCase]:
    cases: list[RagCase] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            item = json.loads(text)
            cases.append(
                RagCase(
                    case_id=str(item["id"]),
                    question=str(item["question"]),
                    category=str(item.get("category") or "general"),
                    expected_chunk_ids=tuple(str(value) for value in item.get("expected_chunk_ids", [])),
                    project_id=(str(item["project_id"]) if item.get("project_id") else None),
                    no_evidence=bool(item.get("no_evidence", False)),
                )
            )
    return cases


def load_rag_corpus(store: KnowledgeStore, path: str | Path) -> int:
    """把评测语料写入指定 KnowledgeStore；返回写入块数（评测使用临时库，不触碰用户数据）。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    added = 0
    for item in payload.get("chunks", []):
        chunk = KnowledgeChunk(
            chunk_id=str(item["chunk_id"]),
            project_id=str(item.get("project_id") or ""),
            repository_id=str(item.get("repository_id") or ""),
            commit_sha=str(item.get("commit_sha") or ""),
            source_type=str(item.get("source_type") or "analysis"),
            file_path=str(item.get("file_path") or ""),
            language=str(item.get("language") or "zh"),
            symbol_name=str(item.get("symbol_name") or ""),
            start_line=int(item.get("start_line") or 0),
            end_line=int(item.get("end_line") or 0),
            content=str(item.get("content") or ""),
        )
        if store.add(chunk):
            added += 1
    return added


def retrieve_chunk_ids(
    store: KnowledgeStore,
    question: str,
    project_id: str | None = None,
    *,
    k: int = 6,
) -> list[str]:
    """与 build_rag_context 一致的合并检索顺序：项目/简历证据 + 通用技术知识，按 score 降序去重。"""
    hits: list[dict[str, object]] = list(
        store.search_hybrid(question, limit=k, project_id=project_id)
    )
    if project_id:
        hits += list(store.search_hybrid(question, limit=k, source_type="technical"))
    hits.sort(key=lambda hit: -float(hit.get("score") or 0.0))
    result: list[str] = []
    seen: set[str] = set()
    for hit in hits:
        chunk_id = str(hit["chunk_id"])
        if chunk_id in seen:
            continue
        seen.add(chunk_id)
        result.append(chunk_id)
        if len(result) >= k:
            break
    return result


def evaluate_rag(
    cases: Sequence[RagCase],
    retriever: Callable[[RagCase], Sequence[str]],
    *,
    k: int = 6,
) -> RagEvalReport:
    if k <= 0:
        raise ValueError("k must be positive")
    results: list[RagCaseResult] = []
    evidence_results: list[RagCaseResult] = []
    no_evidence_results: list[RagCaseResult] = []
    total_relevant = 0
    total_returned = 0
    for case in cases:
        retrieved = tuple(str(item) for item in list(retriever(case))[:k])
        expected = tuple(case.expected_chunk_ids)
        expected_set = set(expected)
        relevant = [chunk for chunk in retrieved if chunk in expected_set]
        relevant_count = len(relevant)
        returned = len(retrieved)
        if case.no_evidence:
            no_evidence_correct = returned == 0
            result = RagCaseResult(
                case_id=case.case_id,
                category=case.category,
                question=case.question,
                retrieved=retrieved,
                expected=expected,
                recall=0.0,
                precision=0.0,
                reciprocal_rank=0.0,
                relevant_retrieved=0,
                returned=returned,
                no_evidence_correct=no_evidence_correct,
            )
            no_evidence_results.append(result)
        else:
            recall = relevant_count / len(expected_set) if expected_set else 0.0
            precision = relevant_count / k
            reciprocal = 0.0
            for rank, chunk in enumerate(retrieved, start=1):
                if chunk in expected_set:
                    reciprocal = 1.0 / rank
                    break
            total_relevant += relevant_count
            total_returned += returned
            result = RagCaseResult(
                case_id=case.case_id,
                category=case.category,
                question=case.question,
                retrieved=retrieved,
                expected=expected,
                recall=recall,
                precision=precision,
                reciprocal_rank=reciprocal,
                relevant_retrieved=relevant_count,
                returned=returned,
                no_evidence_correct=None,
            )
            evidence_results.append(result)
        results.append(result)

    evidence_count = len(evidence_results)
    no_evidence_count = len(no_evidence_results)
    recall_at_k = sum(item.recall for item in evidence_results) / evidence_count if evidence_count else 0.0
    precision_at_k = sum(item.precision for item in evidence_results) / evidence_count if evidence_count else 0.0
    mrr = sum(item.reciprocal_rank for item in evidence_results) / evidence_count if evidence_count else 0.0
    evidence_relevance = total_relevant / total_returned if total_returned else 0.0
    wrong_evidence_rate = (1.0 - evidence_relevance) if total_returned else 0.0
    no_evidence_rate = (
        sum(1 for item in no_evidence_results if item.no_evidence_correct) / no_evidence_count
        if no_evidence_count
        else 0.0
    )
    return RagEvalReport(
        k=k,
        evidence_cases=evidence_count,
        no_evidence_cases=no_evidence_count,
        recall_at_k=recall_at_k,
        precision_at_k=precision_at_k,
        mrr=mrr,
        evidence_relevance=evidence_relevance,
        wrong_evidence_rate=wrong_evidence_rate,
        no_evidence_recognition_rate=no_evidence_rate,
        results=results,
    )


def evaluate_store_rag(
    store: KnowledgeStore,
    cases: Iterable[RagCase],
    *,
    k: int = 6,
) -> RagEvalReport:
    """便捷入口：用 KnowledgeStore.search_hybrid 合并检索评测一组用例。"""
    case_list = list(cases)
    return evaluate_rag(
        case_list,
        lambda case: retrieve_chunk_ids(store, case.question, case.project_id, k=k),
        k=k,
    )
