"""V2：轻量级回答质量检查（确定性、低延迟）+ 可选高风险 LLM 复核。

检查项：
- empty：空回答；
- too_long：超过当前风格字数上限；
- repetition：重复句子/片段；
- off_topic：与问题几乎无词汇重叠（仅对有明确内容的问题判断）；
- unsupported_personal_claim：个人经历/项目题里出现“我负责/我主导/我优化…”等
  个人归属或成果断言，但上下文没有任何个人证据（简历/项目/代码）；
- unverified_metric：回答给出百分比/提升幅度等量化成果，但证据中不含任何数字。

质量检查不阻塞流式输出；仅在检测到高风险问题时在答案末尾追加简短提示（caveat），
并把结构化结果写入任务状态供 API 查询。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from ..detection import AnswerContext, QuestionType, resolve_style
from ..knowledge import cjk_bigrams, query_terms

PERSONAL_CLAIM = re.compile(
    r"(我负责|我主导|我独立|我实现|我设计|我开发|我搭建|我完成|我参与|我推动|我优化|"
    r"我重构|我解决|我主导了|我的项目|我们团队|我带领|我编写)"
)
METRIC = re.compile(
    r"(\d+(?:\.\d+)?\s*%|\d+(?:\.\d+)?\s*倍|提升[了到]?\s*\d|降低[了到]?\s*\d|"
    r"减少[了到]?\s*\d|缩短[了到]?\s*\d|从\s*\d+[^，。；]{0,8}(到|至|降到|提升到)\s*\d+)"
)
_SENTENCE_SPLIT = re.compile(r"[。！？!?；;\n]+")
_PERSONAL_TYPES = {QuestionType.PROJECT, QuestionType.BEHAVIORAL}
_PERSONAL_TOPICS = {
    "project_experience",
    "project_architecture",
    "code_implementation",
    "behavioral",
    "hr",
}


@dataclass(frozen=True)
class QualityReport:
    ok: bool
    issues: tuple[str, ...]
    risk: str  # low | medium | high
    answer_chars: int
    checked_ms: float
    details: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "issues": list(self.issues),
            "risk": self.risk,
            "answerChars": self.answer_chars,
            "checkedMs": self.checked_ms,
            "details": list(self.details),
        }


class AnswerQualityChecker:
    def __init__(self, *, min_topic_overlap: int = 1) -> None:
        self._min_topic_overlap = min_topic_overlap

    def check(self, answer: str, context: AnswerContext) -> QualityReport:
        started = time.perf_counter()
        text = answer.strip()
        style = resolve_style(context.answer_style_key)
        issues: list[str] = []
        details: list[str] = []
        risk = "low"

        if not text:
            issues.append("empty")
            risk = "high"
            return self._report(issues, risk, text, details, started)

        if len(text) > style.max_chars:
            issues.append("too_long")
            details.append(f"length={len(text)}>{style.max_chars}")
            risk = _max_risk(risk, "medium")

        repeated = _repeated_segment(text)
        if repeated:
            issues.append("repetition")
            details.append(f"repeated={repeated[:30]}")
            risk = _max_risk(risk, "medium")

        if self._is_off_topic(text, context):
            issues.append("off_topic")
            details.append("no_keyword_overlap")
            risk = _max_risk(risk, "medium")

        has_personal_evidence = _has_personal_evidence(context)
        is_personal = context.question_type in _PERSONAL_TYPES or context.question_topic in _PERSONAL_TOPICS
        if is_personal and not has_personal_evidence and PERSONAL_CLAIM.search(text):
            issues.append("unsupported_personal_claim")
            details.append("personal_claim_without_evidence")
            risk = "high"

        if METRIC.search(text) and not _evidence_has_number(context):
            issues.append("unverified_metric")
            details.append("metric_without_numeric_evidence")
            risk = _max_risk(risk, "high" if is_personal else "medium")

        return self._report(issues, risk, text, details, started)

    @staticmethod
    def _is_off_topic(text: str, context: AnswerContext) -> bool:
        question = context.question_text
        if context.question_type in (QuestionType.GENERAL, QuestionType.STATEMENT):
            return False
        if len(text) < 40:
            return False
        terms = query_terms(question)
        if not terms:
            return False
        haystack = text.lower()
        overlap = sum(1 for term in terms if term in haystack)
        if overlap > 0:
            return False
        # 中文回答与中文问题：用二元组再判断一次，避免整句分词差异误报。
        grams = cjk_bigrams(text)
        return not (grams & set(terms))

    @staticmethod
    def _report(
        issues: list[str],
        risk: str,
        text: str,
        details: list[str],
        started: float,
    ) -> QualityReport:
        return QualityReport(
            ok=not issues,
            issues=tuple(issues),
            risk=risk,
            answer_chars=len(text),
            checked_ms=round((time.perf_counter() - started) * 1000, 3),
            details=tuple(details),
        )


def caveat_for(report: QualityReport) -> str | None:
    """高风险问题返回给用户看的简短提示；低风险返回 None。"""
    if report.ok:
        return None
    notes: list[str] = []
    if "unsupported_personal_claim" in report.issues:
        notes.append("该回答涉及个人经历，但当前简历/项目证据不足，请按实际经历确认后再表述。")
    if "unverified_metric" in report.issues:
        notes.append("回答中的量化成果缺少证据支撑，请确认数据真实后再使用。")
    if not notes:
        return None
    return "\n\n（提示：" + " ".join(notes) + "）"


@dataclass
class LlmQualityReviewer:
    """高风险时的可选模型复核；失败/超时静默降级，不阻塞回答。"""

    complete: object  # Callable[..., Awaitable[str]]
    timeout_seconds: float = 6.0
    extra_issues: list[str] = field(default_factory=list)

    async def review(self, *, question: str, answer: str, report: QualityReport) -> QualityReport:
        import asyncio
        import json

        prompt = (
            "你是面试回答质量复核器。只输出 JSON："
            '{"issues":["..."],"risk":"low|medium|high"}。'
            "检查：是否答非所问、是否自相矛盾、是否编造个人经历或数据、是否有明显技术错误。"
            "没有问题返回空数组。\n"
            f"问题：{question}\n回答：{answer[:2000]}"
        )
        try:
            raw = await asyncio.wait_for(
                self.complete(  # type: ignore[operator]
                    [
                        {"role": "system", "content": "只输出 JSON。"},
                        {"role": "user", "content": prompt},
                    ],
                    max_tokens=160,
                ),
                timeout=self.timeout_seconds,
            )
            data = json.loads(str(raw))
        except Exception:
            return report
        extra = tuple(str(item) for item in (data.get("issues") or []) if item)[:6]
        if not extra:
            return report
        risk = str(data.get("risk") or "medium")
        if risk not in ("low", "medium", "high"):
            risk = "medium"
        merged = tuple(dict.fromkeys((*report.issues, *extra)))
        return QualityReport(
            ok=False,
            issues=merged,
            risk=_max_risk(report.risk, risk),
            answer_chars=report.answer_chars,
            checked_ms=report.checked_ms,
            details=report.details,
        )


def _max_risk(left: str, right: str) -> str:
    order = {"low": 0, "medium": 1, "high": 2}
    return left if order.get(left, 0) >= order.get(right, 0) else right


def _repeated_segment(text: str) -> str | None:
    segments = [item.strip() for item in _SENTENCE_SPLIT.split(text) if len(item.strip()) >= 12]
    seen: set[str] = set()
    for segment in segments:
        if segment in seen:
            return segment
        seen.add(segment)
    return None


def _has_personal_evidence(context: AnswerContext) -> bool:
    if not context.project_evidence:
        return False
    for entry in context.evidence_provenance:
        provenance = str(entry.get("provenance") or "")
        if provenance in ("resume", "user_confirmed", "code_inferred"):
            return True
    # 兼容没有 provenance 字段的调用方：非空项目证据即视为有证据。
    return not context.evidence_provenance


def _evidence_has_number(context: AnswerContext) -> bool:
    pool = " ".join((*context.project_evidence, *context.technical_knowledge))
    return bool(re.search(r"\d", pool))
