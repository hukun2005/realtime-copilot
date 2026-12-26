"""V2.1 阶段七：RAG 检索评测集、指标与 Hybrid 检索优化回归。"""

from __future__ import annotations

from pathlib import Path

from copilot_core.evaluation import (
    RagCase,
    evaluate_rag,
    evaluate_store_rag,
    load_rag_cases,
    load_rag_corpus,
)
from copilot_core.knowledge import KnowledgeChunk, KnowledgeStore, query_terms
from copilot_core.rag import build_rag_context
from copilot_core.storage import close, open_database

ROOT = Path(__file__).resolve().parents[3]
DATASET = ROOT / "evaluation" / "dataset" / "rag_v2.jsonl"
CORPUS = ROOT / "evaluation" / "dataset" / "rag_corpus_v2.json"


def _chunk(
    chunk_id: str,
    *,
    content: str,
    project: str = "rp_1",
    source: str = "analysis",
    path: str = "src/store.ts",
    symbol: str = "useStore",
    start: int = 3,
    end: int = 8,
) -> KnowledgeChunk:
    return KnowledgeChunk(
        chunk_id=chunk_id,
        project_id=project,
        repository_id="repo_1",
        commit_sha="abc123",
        source_type=source,
        file_path=path,
        language="ts",
        symbol_name=symbol,
        start_line=start,
        end_line=end,
        content=content,
    )


def test_query_terms_skips_noise_bigrams_across_stopwords() -> None:
    terms = query_terms("为什么项目使用 Redis？")
    assert "redis" in terms
    for noise in ("为什", "么项", "目使", "使用", "项目"):
        assert noise not in terms
    terms2 = query_terms("项目取得了什么成果？")
    assert "成果" in terms2
    assert "得了" not in terms2 and "么成" not in terms2


def test_rag_dataset_metrics(tmp_path: Path) -> None:
    connection = open_database(tmp_path / "rag_eval.db")
    try:
        store = KnowledgeStore(connection)
        added = load_rag_corpus(store, CORPUS)
        assert added == 14
        cases = load_rag_cases(DATASET)
        assert len(cases) == 12
        report = evaluate_store_rag(store, cases, k=6)
        assert report.evidence_cases == 10
        assert report.no_evidence_cases == 2
        assert report.recall_at_k >= 0.9
        assert report.mrr >= 0.9
        assert report.evidence_relevance >= 0.6
        assert report.wrong_evidence_rate <= 0.4
        assert report.no_evidence_recognition_rate == 1.0

        by_id = {item.case_id: item for item in report.results}
        assert "kc_tech_redis" in by_id["rag_006"].retrieved
        assert by_id["rag_006"].retrieved[0] == "kc_tech_redis"
        assert "kc_code_pinia" in by_id["rag_003"].retrieved
        assert "kc_resume_stack" in by_id["rag_008"].retrieved
        assert by_id["rag_011"].retrieved == ()
        assert by_id["rag_012"].retrieved == ()
        assert by_id["rag_011"].no_evidence_correct is True
    finally:
        close(connection)


def test_hybrid_search_searches_file_path_and_ranks_by_field(tmp_path: Path) -> None:
    connection = open_database(tmp_path / "rag_path.db")
    try:
        store = KnowledgeStore(connection)
        store.add(
            _chunk(
                "kc_inventory",
                content="库存预警逻辑在 checkStock 中实现，低于安全库存写入预警记录。",
                path="services/inventory.py",
                symbol="checkStock",
            )
        )
        store.add(
            _chunk(
                "kc_unrelated",
                content="用户登录与权限校验逻辑。",
                path="services/auth.py",
                symbol="login",
            )
        )
        hits = store.search_hybrid("inventory.py 里库存预警怎么实现", limit=5)
        ids = [hit["chunk_id"] for hit in hits]
        assert ids and ids[0] == "kc_inventory"
        assert "kc_unrelated" not in ids
    finally:
        close(connection)


def test_hybrid_search_dedupes_identical_content(tmp_path: Path) -> None:
    connection = open_database(tmp_path / "rag_dedupe.db")
    try:
        store = KnowledgeStore(connection)
        content = "Redis 缓存穿透可通过缓存空值、布隆过滤器与互斥重建解决。"
        for chunk_id in ("kc_dup_a", "kc_dup_b"):
            store.add(
                _chunk(
                    chunk_id,
                    content=content,
                    project="",
                    source="technical",
                    path="",
                    symbol="redis_cache",
                    start=0,
                    end=0,
                )
            )
        hits = store.search_hybrid("Redis 缓存穿透怎么解决", limit=5)
        assert len(hits) == 1
        assert hits[0]["chunk_id"] == "kc_dup_a"
    finally:
        close(connection)


def test_hybrid_search_project_filter_excludes_other_project(tmp_path: Path) -> None:
    connection = open_database(tmp_path / "rag_filter.db")
    try:
        store = KnowledgeStore(connection)
        store.add(_chunk("kc_a", content="Pinia 用户模块状态", project="rp_1"))
        store.add(_chunk("kc_b", content="Pinia 用户模块状态", project="rp_2"))
        hits = store.search_hybrid("Pinia 状态", limit=5, project_id="rp_2")
        assert {hit["chunk_id"] for hit in hits} == {"kc_b"}
    finally:
        close(connection)


def test_build_rag_context_citations_preserve_path_and_lines(tmp_path: Path) -> None:
    connection = open_database(tmp_path / "rag_cite.db")
    try:
        store = KnowledgeStore(connection)
        load_rag_corpus(store, CORPUS)
        rag = build_rag_context(query="为什么项目前端选择 Pinia 做状态管理？", store=store, project_id="rp_ai_erp")
        assert rag.project_evidence
        citations = {item["chunk_id"]: item for item in rag.citations}
        assert "kc_code_pinia" in citations
        pinia = citations["kc_code_pinia"]
        assert pinia["file_path"] == "apps/web/src/stores/inventory.ts"
        assert (pinia["start_line"], pinia["end_line"]) == (1, 30)
        assert pinia["symbol_name"] == "useInventoryStore"
        assert any("apps/web/src/stores/inventory.ts:1-30" in item for item in rag.project_evidence)
        assert any("Pinia" in item for item in rag.technical_knowledge)

        empty = build_rag_context(query="你们公司去年的营收是多少？", store=store, project_id="rp_ai_erp")
        assert empty.project_evidence == [] and empty.technical_knowledge == []
        assert "project_evidence" in empty.missing and "technical_knowledge" in empty.missing
    finally:
        close(connection)


def test_evaluate_rag_metric_formulas() -> None:
    cases = [
        RagCase("c1", "q1", "tech", ("a", "b")),
        RagCase("c2", "q2", "tech", ("c",)),
        RagCase("c3", "q3", "no_evidence", (), no_evidence=True),
        RagCase("c4", "q4", "no_evidence", (), no_evidence=True),
    ]
    retrieved = {
        "q1": ["x", "a"],  # recall 0.5, P@2 0.5, RR 1/2, relevant 1 / returned 2
        "q2": ["c"],  # recall 1.0, P@2 0.5, RR 1, relevant 1 / returned 1
        "q3": [],
        "q4": ["z"],
    }
    report = evaluate_rag(cases, lambda case: retrieved[case.question], k=2)
    assert report.evidence_cases == 2
    assert report.no_evidence_cases == 2
    assert report.recall_at_k == (0.5 + 1.0) / 2
    assert report.precision_at_k == (0.5 + 0.5) / 2
    assert report.mrr == (0.5 + 1.0) / 2
    assert report.evidence_relevance == 2 / 3
    assert abs(report.wrong_evidence_rate - (1 / 3)) < 1e-9
    assert report.no_evidence_recognition_rate == 0.5
