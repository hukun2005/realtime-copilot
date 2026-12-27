"""V2.1：AI 回答真实性门禁、证据等级与流式风险状态。

证据等级（不可混淆）：
- A：用户明确确认的个人经历（USER_CONFIRMED）；
- B：简历/项目资料有明确记录，但个人贡献尚未确认（RESUME）；
- C：GitHub 代码/分析中存在实现，但个人贡献不明确（CODE_INFERRED）；
- D：通用技术知识或模型推断（TECHNICAL / 无个人证据）；
- NONE：个人经历问题但完全没有个人证据。

流式风险状态：
- SAFE：已完成完整检查且未发现问题；
- REVIEWING：存在需要核实的内容，或尚未完成检查（流式阶段默认，不能直接标记 SAFE）；
- UNSUPPORTED：检测到缺少证据支持的个人经历/成果陈述；
- FAILED：回答生成或验证失败。

说明：本模块是确定性启发式检查（句子级个人归属/成果断言 + 证据词覆盖），
用于低延迟的流式风险提示；不等价于语义级事实核查。可选 LLM 复核见 quality.py。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from ..detection import EVIDENCE_LEVEL_RULES, AnswerContext, QuestionType
from ..knowledge import cjk_bigrams, query_terms

RISK_SAFE = "safe"
RISK_REVIEWING = "reviewing"
RISK_UNSUPPORTED = "unsupported"
RISK_FAILED = "failed"

_RISK_ORDER = {RISK_SAFE: 0, RISK_REVIEWING: 1, RISK_UNSUPPORTED: 2, RISK_FAILED: 3}


class EvidenceLevel(StrEnum):
    A = "A"
    B = "B"
    C = "C"
    D = "D"
    NONE = "NONE"


LEVEL_RULES: dict[str, str] = EVIDENCE_LEVEL_RULES

_PERSONAL_TYPES = {QuestionType.PROJECT, QuestionType.BEHAVIORAL}
_PERSONAL_TOPICS = {
    "project_experience",
    "project_architecture",
    "code_implementation",
    "behavioral",
    "hr",
}
# 只有明确指向候选人本人的问法才算个人经历问题；
# “为什么用 B+ 树/如何解决死锁”这类无主语的通用技术问法不算（避免误判）。
_PERSONAL_QUESTION = re.compile(
    r"((你|您)(的)?(项目|成果|职责|贡献|工作|经历|负责|做|主导|实现|设计|开发|搭建|完成|参与|推动|优化|重构|解决|编写|带领|取得|遇到))"
)

# 句子级个人归属/成果断言（不是单个关键词全局匹配）
# 允许“我在项目里负责……”这类带地点状语的表达，但不匹配“我觉得这个设计不错”这类非归属句。
_CLAIM_PATTERN = re.compile(
    r"(我(在[^，。；]{0,12})?(负责|主导|独立|实现|设计|开发|搭建|完成|参与|推动|优化|重构|解决|编写|带领|"
    r"做了|写过|使用|选择|取得|提升|降低|减少|缩短|改进|独立完成)|"
    r"我们团队|我的项目)"
)
_OWNERSHIP_VERBS = re.compile(
    r"(负责|主导|独立|带领|推动|取得|提升|降低|减少|缩短|改进|完成|搭建|开发|实现|设计|编写|重构|优化|解决)"
)
_SENTENCE_SPLIT = re.compile(r"[。！？!?；;\n]+")
_METRIC = re.compile(
    r"(\d+(?:\.\d+)?\s*%|\d+(?:\.\d+)?\s*倍|提升[了到]?\s*\d|降低[了到]?\s*\d|"
    r"减少[了到]?\s*\d|缩短[了到]?\s*\d|从\s*\d+[^，。；]{0,8}(到|至|降到|提升到)\s*\d+)"
)


@dataclass(frozen=True)
class EvidenceGate:
    personal: bool
    level: EvidenceLevel
    provenances: tuple[str, ...]
    has_evidence: bool
    evidence_terms: frozenset[str]
    missing: bool
    reasons: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return self.level.value

    def to_dict(self) -> dict[str, object]:
        return {
            "personal": self.personal,
            "level": self.level.value,
            "provenances": list(self.provenances),
            "hasEvidence": self.has_evidence,
            "missing": self.missing,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class RiskAssessment:
    risk: str
    reasons: tuple[str, ...]
    claims: tuple[str, ...]
    unsupported_claims: tuple[str, ...]
    needs_confirmation: tuple[str, ...]
    suggestions: tuple[str, ...]
    evidence_coverage: float
    level: str

    def to_dict(self) -> dict[str, object]:
        return {
            "risk": self.risk,
            "reasons": list(self.reasons),
            "claims": list(self.claims),
            "unsupportedClaims": list(self.unsupported_claims),
            "needsConfirmation": list(self.needs_confirmation),
            "suggestions": list(self.suggestions),
            "evidenceCoverage": self.evidence_coverage,
            "evidenceLevel": self.level,
        }


def is_personal_text(text: str) -> bool:
    """判断问题文本是否明确指向候选人本人经历（供 RAG 决定是否注入简历内容）。"""
    return bool(_PERSONAL_QUESTION.search(text or ""))


def is_personal_question(context: AnswerContext) -> bool:
    if context.question_type in _PERSONAL_TYPES:
        return True
    if context.question_topic in _PERSONAL_TOPICS:
        return True
    return is_personal_text(context.question_text)


def evaluate_gate(context: AnswerContext) -> EvidenceGate:
    """生成前证据门禁：判断问题是否需要个人经历证据，并给出最高证据等级。"""
    personal = is_personal_question(context)
    provenances = tuple(
        dict.fromkeys(
            str(item.get("provenance") or "") for item in context.evidence_provenance if item.get("provenance")
        )
    )
    has_evidence = bool(context.project_evidence)
    reasons: list[str] = []
    if "user_confirmed" in provenances:
        level = EvidenceLevel.A
    elif "resume" in provenances:
        level = EvidenceLevel.B
    elif "code_inferred" in provenances:
        level = EvidenceLevel.C
    elif has_evidence:
        # 旧调用方/未带 provenance 的项目证据：按 B 级（有记录但未确认）保守处理。
        level = EvidenceLevel.B
        reasons.append("provenance_missing")
    else:
        level = EvidenceLevel.D if not personal else EvidenceLevel.NONE

    evidence_pool = "\n".join(
        (*context.project_evidence, context.resume_summary or "")
    )
    terms: set[str] = set(query_terms(evidence_pool))
    terms.update(cjk_bigrams(evidence_pool))
    missing = personal and level in (EvidenceLevel.NONE, EvidenceLevel.D)
    if missing:
        reasons.append("missing_personal_evidence")
    return EvidenceGate(
        personal=personal,
        level=level,
        provenances=provenances,
        has_evidence=has_evidence,
        evidence_terms=frozenset(terms),
        missing=missing,
        reasons=tuple(reasons),
    )


def extract_personal_claims(text: str) -> tuple[str, ...]:
    """抽取句子级个人归属/成果断言（保留原句）。"""
    claims: list[str] = []
    for sentence in _SENTENCE_SPLIT.split(text):
        item = sentence.strip()
        if not item or not _CLAIM_PATTERN.search(item):
            continue
        claims.append(item[:160])
    return tuple(dict.fromkeys(claims))


# 个人陈述中的泛化动词/名词不作为证据匹配依据，避免“开发/项目”等词掩盖事实不符。
_GENERIC_CLAIM_TERMS = frozenset(
    {
        "负责", "主导", "独立", "实现", "设计", "开发", "搭建", "完成", "参与", "推动", "优化",
        "重构", "解决", "编写", "带领", "取得", "提升", "降低", "减少", "缩短", "改进", "使用",
        "选择", "做了", "写过", "项目", "系统", "模块", "工作", "功能", "经验", "负责了", "主导了",
    }
)


def _claim_supported(claim: str, gate: EvidenceGate) -> bool:
    if not gate.evidence_terms:
        # 没有可比较的证据词（例如只有简短摘要）：不做否定判断，交给风险等级规则。
        return True
    claim_terms = {term for term in query_terms(claim) if term not in _GENERIC_CLAIM_TERMS}
    if not claim_terms:
        return True
    return bool(claim_terms & set(gate.evidence_terms))


def _evidence_has_number(context: AnswerContext) -> bool:
    pool = " ".join((*context.project_evidence, context.resume_summary or ""))
    return bool(re.search(r"\d", pool))


def assess_answer(
    answer: str,
    context: AnswerContext,
    *,
    streaming: bool = False,
    gate: EvidenceGate | None = None,
) -> RiskAssessment:
    """评估回答的真实性风险；流式阶段默认 REVIEWING，完整检查后才可能 SAFE。"""
    gate = gate or evaluate_gate(context)
    text = (answer or "").strip()
    claims = extract_personal_claims(text)
    unsupported: list[str] = []
    needs_confirmation: list[str] = []
    reasons: list[str] = []
    suggestions: list[str] = []
    supported = 0

    for claim in claims:
        ownership = bool(_OWNERSHIP_VERBS.search(claim))
        if not gate.has_evidence or gate.level in (EvidenceLevel.NONE, EvidenceLevel.D):
            unsupported.append(claim)
            _add_reason(reasons, "no_evidence_personal_claim: 回答包含个人经历陈述，但当前没有个人经历证据")
            continue
        if not _claim_supported(claim, gate):
            unsupported.append(claim)
            _add_reason(reasons, "claim_not_supported_by_evidence: 个人陈述与现有证据不匹配")
            continue
        if gate.level is EvidenceLevel.C:
            if ownership:
                unsupported.append(claim)
                _add_reason(reasons, "code_only_claim: 仅有代码证据，不能直接表述为本人亲自完成")
                _add_suggestion(
                    suggestions,
                    "可改为：代码中可以看到相关实现……（个人贡献请本人确认后再表述）",
                )
            else:
                needs_confirmation.append(claim)
                _add_reason(reasons, "needs_user_confirmation: 代码中存在相关实现，个人参与程度需本人确认")
            continue
        if gate.level is EvidenceLevel.B:
            needs_confirmation.append(claim)
            _add_reason(reasons, "needs_user_confirmation: 简历/项目有记录，但个人职责与贡献需本人确认")
            continue
        # A 级：用户已确认，且证据词覆盖通过
        supported += 1
    del supported  # 覆盖率按非 unsupported 陈述计算

    if _METRIC.search(text) and not _evidence_has_number(context):
        _add_reason(reasons, "unverified_metric: 回答包含量化成果，但证据中没有对应数字")
        _add_suggestion(suggestions, "删除或核实量化数据，或改为定性描述（例如“效率有所提升”）。")

    if unsupported:
        risk = RISK_UNSUPPORTED
    elif streaming or needs_confirmation or (not text) or (
        _METRIC.search(text) and not _evidence_has_number(context)
    ):
        risk = RISK_REVIEWING
    elif gate.missing:
        risk = RISK_REVIEWING
        _add_reason(reasons, "missing_personal_evidence: 个人经历证据不足，无法验证个人贡献")
    else:
        risk = RISK_SAFE if not streaming else RISK_REVIEWING

    if streaming and risk == RISK_REVIEWING and not reasons:
        reasons.append("streaming_unverified: 生成尚未结束，真实性检查未完成")
    if risk == RISK_UNSUPPORTED and not suggestions and unsupported:
        _add_suggestion(
            suggestions,
            "当前证据不足以支持上述个人经历表述，建议改为通用思路或说明需结合本人实际经历确认。",
        )

    if not claims:
        coverage = 1.0 if (not gate.personal or gate.has_evidence) else 0.0
    else:
        # 被证据覆盖 = 非 unsupported 的个人陈述（含需本人确认的 B/C 级）
        coverage = round((len(claims) - len(unsupported)) / len(claims), 3)

    return RiskAssessment(
        risk=risk,
        reasons=tuple(reasons[:6]),
        claims=claims,
        unsupported_claims=tuple(unsupported),
        needs_confirmation=tuple(needs_confirmation),
        suggestions=tuple(suggestions[:3]),
        evidence_coverage=coverage,
        level=gate.level.value,
    )


def combine_risk(*risks: str) -> str:
    """合并多个风险状态，取更严格者。"""
    result = RISK_SAFE
    for item in risks:
        if _RISK_ORDER.get(item, 0) > _RISK_ORDER.get(result, 0):
            result = item
    return result


def _add_reason(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)


def _add_suggestion(suggestions: list[str], suggestion: str) -> None:
    if suggestion not in suggestions:
        suggestions.append(suggestion)
