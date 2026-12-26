"""RI-4 / V2：知识块与 SQLite FTS5 检索（含 Hybrid 检索）。"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass

from .text import normalize, query_terms

SOURCE_TYPES = {"resume", "repository", "analysis", "technical"}

_SELECT_COLUMNS = (
    "chunk_id, project_id, repository_id, commit_sha, source_type, "
    "file_path, language, symbol_name, start_line, end_line, content"
)


@dataclass(frozen=True)
class KnowledgeChunk:
    chunk_id: str
    project_id: str
    repository_id: str
    commit_sha: str
    source_type: str
    file_path: str
    language: str
    symbol_name: str
    start_line: int
    end_line: int
    content: str
    embedding_status: str = "pending"

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()


class KnowledgeStore:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def add(self, chunk: KnowledgeChunk) -> bool:
        if chunk.source_type not in SOURCE_TYPES:
            raise ValueError(f"invalid source_type: {chunk.source_type}")
        exists = self._connection.execute(
            "SELECT 1 FROM knowledge_chunks WHERE chunk_id = ?", (chunk.chunk_id,)
        ).fetchone()
        if exists is not None:
            return False
        self._connection.execute(
            """
            INSERT INTO knowledge_chunks(
                chunk_id, project_id, repository_id, commit_sha, source_type,
                file_path, language, symbol_name, start_line, end_line, content,
                content_hash, embedding_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chunk.chunk_id,
                chunk.project_id,
                chunk.repository_id,
                chunk.commit_sha,
                chunk.source_type,
                chunk.file_path,
                chunk.language,
                chunk.symbol_name,
                str(chunk.start_line),
                str(chunk.end_line),
                chunk.content,
                chunk.content_hash,
                chunk.embedding_status,
            ),
        )
        return True

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        project_id: str | None = None,
        repository_id: str | None = None,
        commit_sha: str | None = None,
        source_type: str | None = None,
    ) -> list[dict[str, object]]:
        query = query.strip()
        if not query:
            return []
        clauses = ["knowledge_chunks MATCH ?"]
        params: list[object] = [_fts_query(query)]
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if repository_id:
            clauses.append("repository_id = ?")
            params.append(repository_id)
        if commit_sha:
            clauses.append("commit_sha = ?")
            params.append(commit_sha)
        if source_type:
            clauses.append("source_type = ?")
            params.append(source_type)
        params.append(limit)
        rows = self._connection.execute(
            f"""
            SELECT chunk_id, project_id, repository_id, commit_sha, source_type,
                   file_path, language, symbol_name, start_line, end_line, content,
                   bm25(knowledge_chunks) AS rank
            FROM knowledge_chunks
            WHERE {' AND '.join(clauses)}
            ORDER BY rank LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def search_hybrid(
        self,
        query: str,
        *,
        limit: int = 10,
        project_id: str | None = None,
        repository_id: str | None = None,
        commit_sha: str | None = None,
        source_type: str | None = None,
        min_score: float = 0.15,
    ) -> list[dict[str, object]]:
        """Hybrid 检索：FTS5(trigram) + 关键词 LIKE 召回 → 词覆盖/短语/BM25 重排。

        返回结果附带 ``score``（0-1）、``confidence``（high/medium/low）与 ``rank``，
        并过滤掉无词命中或低相关的块。无外部依赖、确定性。
        """
        text = query.strip()
        terms = query_terms(text)
        if not text or not terms:
            return []
        filters, filter_params = self._filters(
            project_id=project_id,
            repository_id=repository_id,
            commit_sha=commit_sha,
            source_type=source_type,
        )
        candidate_limit = max(limit * 4, 40)
        candidates: dict[str, dict[str, object]] = {}
        fts_ids: set[str] = set()

        fts_terms = [term for term in terms if len(term) >= 3]
        if fts_terms:
            fts_query = " OR ".join('"' + term.replace('"', '""') + '"' for term in fts_terms)
            try:
                rows = self._connection.execute(
                    f"""
                    SELECT {_SELECT_COLUMNS}, bm25(knowledge_chunks) AS rank
                    FROM knowledge_chunks
                    WHERE knowledge_chunks MATCH ?{filters}
                    ORDER BY rank LIMIT ?
                    """,
                    [fts_query, *filter_params, candidate_limit],
                ).fetchall()
            except sqlite3.Error:
                rows = []
            for row in rows:
                item = dict(row)
                candidates[str(item["chunk_id"])] = item
                fts_ids.add(str(item["chunk_id"]))

        # LIKE 回退：覆盖 2 字中文词（trigram 无法匹配）以及 FTS 漏召回。
        for term in terms[:8]:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            rows = self._connection.execute(
                f"""
                SELECT {_SELECT_COLUMNS}
                FROM knowledge_chunks
                WHERE (content LIKE ? ESCAPE '\\' OR symbol_name LIKE ? ESCAPE '\\'){filters}
                LIMIT ?
                """,
                [like, like, *filter_params, candidate_limit],
            ).fetchall()
            for row in rows:
                item = dict(row)
                candidates.setdefault(str(item["chunk_id"]), item)

        if not candidates:
            return []

        lowered_query = normalize(text)
        total_weight = sum(_term_weight(term) for term in terms)
        scored: list[dict[str, object]] = []
        for chunk_id, item in candidates.items():
            haystack = normalize(f"{item.get('content', '')} {item.get('symbol_name', '')}")
            matched = sum(_term_weight(term) for term in terms if term in haystack)
            if matched == 0:
                continue
            coverage = matched / total_weight if total_weight else 0.0
            phrase = 1.0 if lowered_query in normalize(str(item.get("content", ""))) else 0.0
            fts_bonus = 1.0 if chunk_id in fts_ids else 0.0
            score = round(min(1.0, 0.65 * coverage + 0.25 * phrase + 0.10 * fts_bonus), 3)
            if score < min_score:
                continue
            item["score"] = score
            item["confidence"] = "high" if score >= 0.6 else "medium" if score >= 0.3 else "low"
            item.setdefault("rank", None)
            scored.append(item)
        scored.sort(key=lambda item: (-float(item["score"]), str(item["chunk_id"])))
        return scored[:limit]

    def delete_by_projects(self, project_ids: list[str]) -> int:
        """删除若干项目关联的全部知识块（删除简历/项目时清理 PII）。"""
        ids = [item for item in dict.fromkeys(project_ids) if item]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        cursor = self._connection.execute(
            f"DELETE FROM knowledge_chunks WHERE project_id IN ({placeholders})",
            ids,
        )
        return int(cursor.rowcount)

    def delete_by_repository(self, repository_id: str) -> int:
        """删除某仓库的旧知识块（重新分析时避免旧提交证据残留/重复）。"""
        if not repository_id:
            return 0
        cursor = self._connection.execute(
            "DELETE FROM knowledge_chunks WHERE repository_id = ?",
            (repository_id,),
        )
        return int(cursor.rowcount)

    @staticmethod
    def _filters(
        *,
        project_id: str | None,
        repository_id: str | None,
        commit_sha: str | None,
        source_type: str | None,
    ) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        if project_id:
            clauses.append(" AND project_id = ?")
            params.append(project_id)
        if repository_id:
            clauses.append(" AND repository_id = ?")
            params.append(repository_id)
        if commit_sha:
            clauses.append(" AND commit_sha = ?")
            params.append(commit_sha)
        if source_type:
            clauses.append(" AND source_type = ?")
            params.append(source_type)
        return "".join(clauses), params


def _term_weight(term: str) -> int:
    return 2 if len(term) >= 4 else 1


def _fts_query(query: str) -> str:
    escaped = query.replace('"', '""')
    return f'"{escaped}"'
