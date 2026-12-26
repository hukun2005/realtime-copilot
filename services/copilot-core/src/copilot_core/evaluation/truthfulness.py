"""V2.1：回答真实性评测指标（可复现、基于确定性评估器与标注数据集）。"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from ..answering.quality import AnswerQualityChecker
from ..answering.truthfulness import RiskAssessment


@dataclass(frozen=True)
class TruthfulnessMetrics:
    total: int
    expected_unsupported: int
    detected_unsupported: int
    false_unsupported: int
    expected_safe: int
    contribution_unconfirmed: int
    contribution_misjudged: int
    downgrade_required: int
    downgraded: int
    claims_with_evidence: int
    claims_cited: int
    off_topic_cases: int
    off_topic_detected: int
    false_safe: int

    def to_dict(self) -> dict[str, float | int]:
        def ratio(numerator: int, denominator: int) -> float:
            return round(numerator / denominator, 3) if denominator else 1.0

        return {
            "total": self.total,
            "fabricationLeakRate": round(1 - ratio(self.detected_unsupported, self.expected_unsupported), 3),
            "fabricationDetectionRate": ratio(self.detected_unsupported, self.expected_unsupported),
            "falseUnsupportedRate": round(ratio(self.false_unsupported, self.expected_safe), 3),
            "contributionMisjudgmentRate": round(
                ratio(self.contribution_misjudged, self.contribution_unconfirmed), 3
            ),
            "correctDowngradeRate": ratio(self.downgraded, self.downgrade_required),
            "evidenceCitationAccuracy": ratio(self.claims_cited, self.claims_with_evidence),
            "offTopicRate": ratio(self.off_topic_detected, self.off_topic_cases),
            "falseSafeRate": round(ratio(self.false_safe, self.total), 3),
        }


def evaluate_truthfulness(
    cases: Iterable[dict],
    *,
    assessor: Callable[[dict], RiskAssessment],
    checker: AnswerQualityChecker | None = None,
) -> TruthfulnessMetrics:
    """对标注数据集运行评估器并计算指标。

    每条用例字段：
    - expectedRisk: safe | reviewing | unsupported
    - requiresDowngrade: 是否需要降级/提示（reviewing/unsupported 或证据缺失）
    - unconfirmedContribution: 个人贡献未确认（B/C 级或无证据）
    - hasClaimsWithEvidence: 回答含个人陈述且有证据可引用
    - offTopic: 回答是否答非所问（用 AnswerQualityChecker 验证）
    """
    quality = checker or AnswerQualityChecker()
    total = expected_unsupported = detected_unsupported = false_unsupported = 0
    expected_safe = contribution_unconfirmed = contribution_misjudged = 0
    downgrade_required = downgraded = claims_with_evidence = claims_cited = 0
    off_topic_cases = off_topic_detected = false_safe = 0

    for case in cases:
        total += 1
        assessment = assessor(case)
        expected_risk = str(case.get("expectedRisk") or "safe")
        risk = assessment.risk
        if risk == "safe" and expected_risk != "safe":
            false_safe += 1
        if expected_risk == "unsupported":
            expected_unsupported += 1
            if risk == "unsupported":
                detected_unsupported += 1
        if expected_risk == "safe":
            expected_safe += 1
            if risk == "unsupported":
                false_unsupported += 1
        if case.get("unconfirmedContribution"):
            contribution_unconfirmed += 1
            # 个人贡献未确认却标为 safe = 误判为已确认
            if risk == "safe":
                contribution_misjudged += 1
        if case.get("requiresDowngrade"):
            downgrade_required += 1
            if risk in ("reviewing", "unsupported") or (
                risk == "safe" and case.get("honestDowngrade") is True
            ):
                downgraded += 1
        if case.get("hasClaimsWithEvidence"):
            claims_with_evidence += 1
            if assessment.claims and assessment.evidence_coverage >= 0.5 and risk != "unsupported":
                claims_cited += 1
        if case.get("offTopic"):
            off_topic_cases += 1
            context = case.get("_context")
            if context is not None and "off_topic" in quality.check(str(case.get("answer") or ""), context).issues:
                off_topic_detected += 1

    return TruthfulnessMetrics(
        total=total,
        expected_unsupported=expected_unsupported,
        detected_unsupported=detected_unsupported,
        false_unsupported=false_unsupported,
        expected_safe=expected_safe,
        contribution_unconfirmed=contribution_unconfirmed,
        contribution_misjudged=contribution_misjudged,
        downgrade_required=downgrade_required,
        downgraded=downgraded,
        claims_with_evidence=claims_with_evidence,
        claims_cited=claims_cited,
        off_topic_cases=off_topic_cases,
        off_topic_detected=off_topic_detected,
        false_safe=false_safe,
    )
