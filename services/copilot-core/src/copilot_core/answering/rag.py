"""P51-04 / V2：RAG 自动检索 + 个人资料证据 → AnswerContext，失败可降级。"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Callable

from ..detection import AnswerContext, Question, QuestionType
from ..knowledge import PROVENANCE_LABEL, KnowledgeStore, PersonalProfile, Provenance, query_terms
from ..rag import build_rag_context
from .truthfulness import evaluate_gate, is_personal_text


class RagContextBuilder:
    def __init__(
        self,
        store: KnowledgeStore,
        *,
        limit: int = 6,
        profile_provider: Callable[[], PersonalProfile | None] | None = None,
        default_style: str = "natural",
        max_fallback_tokens: int = 2,
    ) -> None:
        self._store = store
        self._limit = limit
        self._profile_provider = profile_provider
        self._default_style = default_style
        self._max_fallback_tokens = max(0, max_fallback_tokens)

    async def build_async(self, question: Question, project_id: str | None) -> AnswerContext:
        """把同步 SQLite 检索放到工作线程，避免阻塞事件循环（连接 check_same_thread=False）。"""
        return await asyncio.to_thread(self.build, question, project_id)

    def build(self, question: Question, project_id: str | None) -> AnswerContext:
        base = AnswerContext(
            question_id=question.id,
            question_text=question.text,
            question_type=question.question_type,
            question_topic=getattr(question, "topic", "general"),
            language=getattr(question, "language", "zh"),
            answer_style_key=self._default_style,
        )
        personal = _needs_profile(question)
        try:
            rag = build_rag_context(
                query=question.text,
                store=self._store,
                project_id=project_id,
                limit=self._limit,
            )
            # V2.1.1：仅当主检索为空时做有限次关键词回退；追问题复用会话上下文，不再重复全量检索。
            if (
                not rag.project_evidence
                and not rag.technical_knowledge
                and question.question_type is not QuestionType.FOLLOW_UP
                and self._max_fallback_tokens > 0
            ):
                for token in query_terms(question.text)[: self._max_fallback_tokens]:
                    rag = build_rag_context(
                        query=token,
                        store=self._store,
                        project_id=project_id,
                        limit=self._limit,
                    )
                    if rag.project_evidence or rag.technical_knowledge:
                        break
        except Exception:
            failed = AnswerContext(
                question_id=base.question_id,
                question_text=base.question_text,
                question_type=base.question_type,
                question_topic=base.question_topic,
                language=base.language,
                answer_style_key=base.answer_style_key,
                missing=("rag_failed",),
            )
            gate = evaluate_gate(failed)
            return dataclasses.replace(
                failed,
                personal_experience=gate.personal,
                evidence_level=gate.level.value,
            )

        evidence = list(rag.project_evidence)
        provenance = list(rag.citations)
        missing = list(rag.missing)
        resume_summary: str | None = None
        selected_projects: list[str] = []

        # V2.1.1：通用技术题不注入大量简历内容，避免无关上下文拖慢首 Token；
        # 仅个人经历/项目/行为题才加载个人资料与简历摘要。
        profile = self._load_profile() if personal else None
        if profile is None:
            if self._profile_provider is not None and personal:
                missing.append("profile")
        else:
            resume_summary = profile.summarize()
            items = profile.evidence_for(question.text, limit=4)
            if project_id:
                scoped = [item for item in items if item.project_id in (project_id, "")]
                items = scoped or items
            seen_content = {item.lower() for item in evidence}
            for item in items:
                line = f"{_profile_prefix(item.provenance)}{item.content}"[:1200]
                if line.lower() not in seen_content:
                    evidence.append(line)
                    seen_content.add(line.lower())
                provenance.append(
                    {
                        "source_type": "profile",
                        "provenance": item.provenance.value,
                        "project_id": item.project_id,
                        "project_name": item.project_name,
                        "source": item.source,
                        "confidence": item.confidence,
                        "score": None,
                    }
                )
                if item.project_name and item.project_name not in selected_projects:
                    selected_projects.append(item.project_name)

        if personal and not evidence and "project_evidence" not in missing:
            missing.append("project_evidence")

        context = AnswerContext(
            question_id=base.question_id,
            question_text=base.question_text,
            question_type=base.question_type,
            question_topic=base.question_topic,
            language=base.language,
            answer_style_key=base.answer_style_key,
            resume_summary=resume_summary,
            selected_projects=tuple(selected_projects),
            project_evidence=tuple(evidence),
            technical_knowledge=tuple(rag.technical_knowledge),
            citations=tuple(rag.citations),
            evidence_provenance=tuple(provenance),
            missing=tuple(dict.fromkeys(missing)),
        )
        gate = evaluate_gate(context)
        return dataclasses.replace(
            context,
            personal_experience=gate.personal,
            evidence_level=gate.level.value,
        )

    def _load_profile(self) -> PersonalProfile | None:
        if self._profile_provider is None:
            return None
        try:
            return self._profile_provider()
        except Exception:
            return None


def _needs_profile(question: Question) -> bool:
    topic = getattr(question, "topic", "general")
    return (
        question.question_type in (QuestionType.PROJECT, QuestionType.BEHAVIORAL)
        or topic.startswith("project_")
        or is_personal_text(question.text)
    )


def _profile_prefix(provenance: Provenance) -> str:
    return f"[{PROVENANCE_LABEL.get(provenance, provenance.value)}] "
