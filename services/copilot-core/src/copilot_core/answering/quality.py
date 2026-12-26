"""V2 / V2.1：回答质量检查（确定性、低延迟）+ 真实性结构化评分 + 可选高风险 LLM 复核。

检查项：
- empty：空回答；
- too_long：超过当前风格字数上限；
- repetition：重复句子/片段；
- off_topic：与问题几乎无词汇重叠（仅对有明确内容的问题判断）；
- unsupported_personal_claim：回答包含缺少证据支持的个人经历/职责/成果断言
  （由 truthfulness 证据门禁按 A/B/C/D 等级判定）；
- unverified_metric：回答给出百分比/提升幅度等量化成果，但证据中不含任何数字。

结构化指标（全部有确定性计算依据，不生成虚假分数）：
- relevanceScore：问题关键词/二元组在回答中的覆盖率（0-1，off_topic 时上限 0.2）；
- evidenceCoverage：个人陈述中被证据覆盖的比例（由 truthfulness 计算）；
- factualRisk：0-1，按 无证据个人陈述 1.0 / 未验证量化 0.8 / 需本人确认 0.5 / 证据缺失 0.4 / 其他 0.1；
- technicalRisk：确定性检查不做技术正确性判断，默认 0.0 并附带 technical_not_checked 警告；
  仅在可选 LLM 复核返回技术错误问题时提升到 0.6；
- verbosityScore：回答字数 / 当前风格上限（上限 1.0）；
- warnings / suggestions / riskState：可读提示与更稳妥的替代表达建议。

质量检查不阻塞流式输出；仅在检测到高风险问题时在答案末尾追加简短提示（caveat），
并把结构化结果写入任务状态供 API 查询。
"""

from __future__ import annotations

import dataclasses
import re
import time
from dataclasses import dataclass, field

from ..detection import AnswerContext, QuestionType, resolve_style
from ..knowledge import cjk_bigrams, query_terms
from .truthfulness import (
    EvidenceLevel,
    assess_answer,
    evaluate_gate,
)

PERSONAL_CLAIM = re.compile(
    r"(我(在[^，。；]{0,12})?(负责|主导|独立|实现|设计|开发|搭建|完成|参与|推动|优化|"
    r"重构|解决|编写|带领|做了|写过|使用|选择|取得|提升|降低|减少|缩短|改进)|我的项目|我们团队)"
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
    relevance_score: float = 1.0
    evidence_coverage: float = 1.0
    factual_risk: float = 0.0
    technical_risk: float = 0.0
    verbosity_score: float = 0.0
    warnings: tuple[str, ...] = ()
    suggestions: tuple[str, ...] = ()
    risk_state: str = "reviewing"
    evidence_level: str = EvidenceLevel.D.value

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "issues": list(self.issues),
            "risk": self.risk,
            "answerChars": self.answer_chars,
            "checkedMs": self.checked_ms,
            "details": list(self.details),
            "relevanceScore": self.relevance_score,
            "evidenceCoverage": self.evidence_coverage,
            "factualRisk": self.factual_risk,
            "technicalRisk": self.technical_risk,
            "verbosityScore": self.verbosity_score,
            "warnings": list(self.warnings),
            "suggestions": list(self.suggestions),
            "riskState": self.risk_state,
            "evidenceLevel": self.evidence_level,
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
        gate = evaluate_gate(context)
        assessment = assess_answer(text, context, gate=gate)

        if not text:
            issues.append("empty")
            risk = "high"
            return self._report(
                issues,
                risk,
                text,
                details,
                started,
                context=context,
                gate=gate,
                assessment=assessment,
                risk_state="reviewing",
                warnings=("empty_answer: 回答为空，无法完成真实性检查",),
                style_max=style.max_chars,
            )

        if len(text) > style.max_chars:
            issues.append("too_long")
            details.append(f"length={len(text)}>{style.max_chars}")
            risk = _max_risk(risk, "medium")

        repeated = _repeated_segment(text)
        if repeated:
            issues.append("repetition")
            details.append(f"repeated={repeated[:30]}")
            risk = _max_risk(risk, "medium")

        off_topic = self._is_off_topic(text, context)
        if off_topic:
            issues.append("off_topic")
            details.append("no_keyword_overlap")
            risk = _max_risk(risk, "medium")

        is_personal = gate.personal
        if assessment.unsupported_claims:
            issues.append("unsupported_personal_claim")
            details.append(f"unsupported_claims={len(assessment.unsupported_claims)}")
            risk = "high"

        if METRIC.search(text) and not _evidence_has_number(context):
            issues.append("unverified_metric")
            details.append("metric_without_numeric_evidence")
            risk = _max_risk(risk, "high" if is_personal else "medium")

        risk_state = assessment.risk
        if issues:
            if "unsupported_personal_claim" in issues or (
                is_personal and "unverified_metric" in issues
            ):
                risk_state = "unsupported"
            elif risk_state == "safe":
                risk_state = "reviewing"
        warnings = list(assessment.reasons)
        if not warnings:
            warnings.append("no_fabrication_detected: 未发现缺少证据支持的个人经历陈述（确定性检查）")

        return self._report(
            issues,
            risk,
            text,
            details,
            started,
            context=context,
            gate=gate,
            assessment=assessment,
            risk_state=risk_state,
            warnings=tuple(warnings),
            style_max=style.max_chars,
            off_topic=off_topic,
        )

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
        *,
        context: AnswerContext,
        gate,
        assessment,
        risk_state: str,
        warnings: tuple[str, ...],
        style_max: int,
        off_topic: bool = False,
    ) -> QualityReport:
        relevance = _relevance_score(text, context, off_topic=off_topic)
        if assessment.unsupported_claims:
            factual = 1.0
        elif "unverified_metric" in issues:
            factual = 0.8
        elif assessment.needs_confirmation:
            factual = 0.5
        elif gate.missing:
            factual = 0.4
        else:
            factual = 0.1
        verbosity = min(1.0, round(len(text) / max(1, style_max), 3)) if text else 0.0
        warning_list = list(warnings)
        # 诚实标注检查边界：确定性检查不做技术正确性判断
        warning_list.append("technical_not_checked: 未进行技术正确性静态校验（可选 LLM 复核）")
        return QualityReport(
            ok=not issues,
            issues=tuple(issues),
            risk=risk,
            answer_chars=len(text),
            checked_ms=round((time.perf_counter() - started) * 1000, 3),
            details=tuple(details),
            relevance_score=relevance,
            evidence_coverage=assessment.evidence_coverage,
            factual_risk=factual,
            technical_risk=0.0,
            verbosity_score=verbosity,
            warnings=tuple(dict.fromkeys(warning_list)),
            suggestions=assessment.suggestions,
            risk_state=risk_state,
            evidence_level=assessment.level,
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
    if report.suggestions:
        notes.append("更稳妥的表达：" + report.suggestions[0])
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
        joined = " ".join(extra).lower()
        factual = report.factual_risk
        technical = report.technical_risk
        risk_state = report.risk_state
        if any(key in joined for key in ("编造", "虚构", "fabricat", "个人经历")):
            factual = max(factual, 1.0)
            risk_state = "unsupported"
        if any(key in joined for key in ("技术错误", "technical", "错误")):
            technical = max(technical, 0.6)
            if risk_state == "safe":
                risk_state = "reviewing"
        warnings = tuple(dict.fromkeys((*report.warnings, *(f"llm_review: {item}" for item in extra))))
        return dataclasses.replace(
            report,
            ok=False,
            issues=merged,
            risk=_max_risk(report.risk, risk),
            factual_risk=factual,
            technical_risk=technical,
            risk_state=risk_state,
            warnings=warnings,
        )


def _relevance_score(text: str, context: AnswerContext, *, off_topic: bool) -> float:
    if not text:
        return 0.0
    if context.question_type in (QuestionType.GENERAL, QuestionType.STATEMENT):
        return 1.0
    terms = query_terms(context.question_text)
    if not terms:
        return 0.8
    haystack = text.lower()
    found = sum(1 for term in terms if term in haystack)
    grams = cjk_bigrams(text)
    found += sum(1 for term in terms if term not in haystack and term in grams)
    score = min(1.0, round(found / len(terms), 3))
    if off_topic:
        return min(score, 0.2)
    return score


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


def _evidence_has_number(context: AnswerContext) -> bool:
    pool = " ".join((*context.project_evidence, context.resume_summary or ""))
    return bool(re.search(r"\d", pool))
