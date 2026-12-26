"""RI-4 个人项目知识库。"""

from .ingest import analysis_summary_chunk, chunks_from_report, chunks_from_resume, technical_chunk
from .profile import (
    PROVENANCE_LABEL,
    PersonalProfile,
    ProfileEvidence,
    ProfileProject,
    Provenance,
    build_profile,
)
from .store import KnowledgeChunk, KnowledgeStore
from .text import cjk_bigrams, overlap_score, query_terms

__all__ = [
    "PROVENANCE_LABEL",
    "KnowledgeChunk",
    "KnowledgeStore",
    "PersonalProfile",
    "ProfileEvidence",
    "ProfileProject",
    "Provenance",
    "analysis_summary_chunk",
    "build_profile",
    "chunks_from_report",
    "chunks_from_resume",
    "cjk_bigrams",
    "overlap_score",
    "query_terms",
    "technical_chunk",
]
