"""P51-04 / V2：RAG 自动检索 + 个人资料证据 → AnswerContext，失败可降级。"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable

from ..detection import AnswerContext, Question, QuestionType
from ..knowledge import PROVENANCE_LABEL, KnowledgeStore, PersonalProfile, Provenance, query_terms
from ..rag import build_rag_context
from .truthfulness import evaluate_gate


class RagContextBuilder:
    def __init__(
        self,
        store: KnowledgeStore,
        *,
        limit: int = 6,
        profile_provider: Callable[[], PersonalProfile | None] | None = None,
        default_style: str = "natural",
    ) -> None:
        self._store = store
        self._limit = limit
        self._profile_provider = profile_provider
        self._default_style = default_style

    def build(self, question: Question, project_id: str | None) -> AnswerContext:
        base = AnswerContext(
            question_id=question.id,
            question_text=question.text,
            question_type=question.question_type,
            question_topic=getattr(question, "topic", "general"),
            language=getattr(question, "language", "zh"),
            answer_style_key=self._default_style,
        )
        try:
            rag = build_rag_context(
                query=question.text,
                store=self._store,
                project_id=project_id,
                limit=self._limit,
            )
            if not rag.project_evidence and not rag.technical_knowledge:
                for token in query_terms(question.text):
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

        profile = self._load_profile()
        if profile is None:
            if self._profile_provider is not None and _needs_profile(question):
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

        if _needs_profile(question) and not evidence and "project_evidence" not in missing:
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
    return question.question_type in (QuestionType.PROJECT, QuestionType.BEHAVIORAL) or topic.startswith(
        "project_"
    )


def _profile_prefix(provenance: Provenance) -> str:
    return f"[{PROVENANCE_LABEL.get(provenance, provenance.value)}] "
