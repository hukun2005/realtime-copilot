"""ASR 评测指标：字符错误率（CER）与词错误率（WER）。

口径：

- 文本先做 NFKC、小写、去标点/符号/控制字符。
- CER 以字符为单位（空白不计）；WER 以 Latin 词 + 单个 CJK 字符为单位。
- 空参考：hypothesis 为空记 0 错误，否则记 1 次幻觉；空参考样本不进入
  CER/WER 的 micro/macro 汇总，单独报告。
- 汇总同时给 micro（总错误/总参考单元）与 macro（逐样本平均）。
"""

from __future__ import annotations

import itertools
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from .latency import percentile


@dataclass(frozen=True)
class EditCounts:
    substitutions: int
    insertions: int
    deletions: int
    reference_length: int
    hypothesis_length: int

    @property
    def errors(self) -> int:
        return self.substitutions + self.insertions + self.deletions

    @property
    def rate(self) -> float:
        if self.reference_length == 0:
            return 0.0 if self.hypothesis_length == 0 else 1.0
        return self.errors / self.reference_length


@dataclass(frozen=True)
class SampleScore:
    sample_id: str
    category: str
    cer: float
    wer: float
    cer_counts: EditCounts
    wer_counts: EditCounts
    reference: str
    hypothesis: str
    hallucination: bool = False


@dataclass
class AggregateScore:
    sample_count: int
    scored_samples: int
    empty_reference_samples: int
    hallucinations: int
    cer_micro: float
    wer_micro: float
    cer_macro: float
    wer_macro: float
    total_cer_errors: int = 0
    total_cer_reference: int = 0
    total_wer_errors: int = 0
    total_wer_reference: int = 0
    per_category: dict[str, dict[str, float]] = field(default_factory=dict)


def normalize_text(text: str) -> str:
    """NFKC + 小写 + 去标点/符号/控制字符，保留字母、数字、CJK 与空白。"""
    normalized = unicodedata.normalize("NFKC", text).lower()
    kept = []
    for char in normalized:
        if char.isspace():
            kept.append(" ")
            continue
        category = unicodedata.category(char)
        if category[0] in ("P", "S", "C", "Z", "M"):
            continue
        kept.append(char)
    return "".join(kept).strip()


def cer_units(text: str) -> list[str]:
    """CER 单元：去除空白后的字符序列。"""
    return [char for char in normalize_text(text) if not char.isspace()]


def wer_units(text: str) -> list[str]:
    """WER 单元：Latin/数字按词，CJK 按单字。"""
    units: list[str] = []
    word: list[str] = []
    for char in normalize_text(text):
        if "\u4e00" <= char <= "\u9fff" or "\u3400" <= char <= "\u4dbf":
            if word:
                units.append("".join(word))
                word.clear()
            units.append(char)
        elif char.isalnum():
            word.append(char)
        else:
            if word:
                units.append("".join(word))
                word.clear()
    if word:
        units.append("".join(word))
    return units


def edit_counts(reference: Sequence[str], hypothesis: Sequence[str]) -> EditCounts:
    """Levenshtein 对齐并回填替换/插入/删除计数。"""
    rows = len(reference) + 1
    columns = len(hypothesis) + 1
    cost = [[0] * columns for _ in range(rows)]
    for row in range(rows):
        cost[row][0] = row
    for column in range(columns):
        cost[0][column] = column
    for row in range(1, rows):
        for column in range(1, columns):
            substitution = cost[row - 1][column - 1] + (reference[row - 1] != hypothesis[column - 1])
            deletion = cost[row - 1][column] + 1
            insertion = cost[row][column - 1] + 1
            cost[row][column] = min(substitution, deletion, insertion)

    substitutions = insertions = deletions = 0
    row, column = len(reference), len(hypothesis)
    while row > 0 or column > 0:
        if (
            row > 0
            and column > 0
            and reference[row - 1] == hypothesis[column - 1]
            and cost[row][column] == cost[row - 1][column - 1]
        ):
            row -= 1
            column -= 1
        elif row > 0 and column > 0 and cost[row][column] == cost[row - 1][column - 1] + 1:
            substitutions += 1
            row -= 1
            column -= 1
        elif row > 0 and cost[row][column] == cost[row - 1][column] + 1:
            deletions += 1
            row -= 1
        else:
            insertions += 1
            column -= 1

    return EditCounts(
        substitutions=substitutions,
        insertions=insertions,
        deletions=deletions,
        reference_length=len(reference),
        hypothesis_length=len(hypothesis),
    )


def score_sample(
    *,
    sample_id: str,
    category: str,
    reference: str,
    hypothesis: str,
) -> SampleScore:
    if not normalize_text(reference):
        hallucination = bool(normalize_text(hypothesis))
        return SampleScore(
            sample_id=sample_id,
            category=category,
            cer=1.0 if hallucination else 0.0,
            wer=1.0 if hallucination else 0.0,
            cer_counts=EditCounts(0, 0, 0, 0, len(cer_units(hypothesis))),
            wer_counts=EditCounts(0, 0, 0, 0, len(wer_units(hypothesis))),
            reference=reference,
            hypothesis=hypothesis,
            hallucination=hallucination,
        )
    cer = edit_counts(cer_units(reference), cer_units(hypothesis))
    wer = edit_counts(wer_units(reference), wer_units(hypothesis))
    return SampleScore(
        sample_id=sample_id,
        category=category,
        cer=cer.rate,
        wer=wer.rate,
        cer_counts=cer,
        wer_counts=wer,
        reference=reference,
        hypothesis=hypothesis,
    )


@dataclass(frozen=True)
class TermAccuracy:
    """技术术语识别准确率：只统计参考文本中出现的术语。"""

    total: int
    correct: int
    missing: tuple[str, ...]
    wrong: tuple[str, ...]
    accuracy: float


def _contains_term(text: str, term: str) -> bool:
    if term.isascii():
        return term.lower() in text.lower()
    return term in text


def term_accuracy(
    reference: str,
    hypothesis: str,
    terms: Sequence[str],
) -> TermAccuracy:
    """参考文本中出现的术语有多少在识别结果中正确保留。

    - 大小写不敏感（Latin），中文精确匹配；
    - ``missing``：参考里有、识别结果里没有；
    - ``wrong``：识别结果里出现但参考里没有的术语（误识别/幻觉术语）。
    """
    expected = [term for term in dict.fromkeys(terms) if term and _contains_term(reference, term)]
    correct = [term for term in expected if _contains_term(hypothesis, term)]
    missing = tuple(term for term in expected if term not in correct)
    wrong = tuple(
        term
        for term in dict.fromkeys(terms)
        if term and _contains_term(hypothesis, term) and not _contains_term(reference, term)
    )
    accuracy = round(len(correct) / len(expected), 4) if expected else 1.0
    return TermAccuracy(
        total=len(expected),
        correct=len(correct),
        missing=missing,
        wrong=wrong,
        accuracy=accuracy,
    )


@dataclass(frozen=True)
class PartialStability:
    """Partial 稳定性：相邻 partial 修订之间的平均字符抖动率。"""

    revision_count: int
    change_count: int
    average_churn: float
    stability: float

    def to_dict(self) -> dict[str, float | int]:
        return {
            "revisionCount": self.revision_count,
            "changeCount": self.change_count,
            "averageChurn": round(self.average_churn, 4),
            "stability": round(self.stability, 4),
        }


def partial_stability(revisions: Sequence[str]) -> PartialStability:
    """根据同一片段的 partial 序列计算稳定性（1 表示完全稳定，0 表示每次都大幅变化）。"""
    items = list(revisions)
    if len(items) <= 1:
        return PartialStability(len(items), 0, 0.0, 1.0)
    churns: list[float] = []
    changes = 0
    for previous, current in itertools.pairwise(items):
        if normalize_text(previous) == normalize_text(current):
            churns.append(0.0)
            continue
        changes += 1
        left = cer_units(previous)
        right = cer_units(current)
        denominator = max(len(left), len(right), 1)
        churns.append(min(1.0, edit_counts(left, right).errors / denominator))
    average = sum(churns) / len(churns)
    return PartialStability(
        revision_count=len(items),
        change_count=changes,
        average_churn=average,
        stability=max(0.0, 1.0 - average),
    )


_NUMERIC_TOKEN = re.compile(r"\d+(?:\.\d+)?%?")


@dataclass(frozen=True)
class NumericAccuracy:
    """数字识别准确率：参考文本中的数字/百分比 token 是否在识别结果中保留。"""

    total: int
    correct: int
    missing: tuple[str, ...]
    wrong: tuple[str, ...]
    accuracy: float

    def to_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "correct": self.correct,
            "missing": list(self.missing),
            "wrong": list(self.wrong),
            "accuracy": self.accuracy,
        }


def numeric_tokens(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text or "")
    return _NUMERIC_TOKEN.findall(normalized)


def numeric_accuracy(reference: str, hypothesis: str) -> NumericAccuracy:
    expected = list(dict.fromkeys(numeric_tokens(reference)))
    actual = list(dict.fromkeys(numeric_tokens(hypothesis)))
    actual_set = set(actual)
    expected_set = set(expected)
    correct = [token for token in expected if token in actual_set]
    missing = tuple(token for token in expected if token not in actual_set)
    wrong = tuple(token for token in actual if token not in expected_set)
    accuracy = round(len(correct) / len(expected), 4) if expected else 1.0
    return NumericAccuracy(
        total=len(expected),
        correct=len(correct),
        missing=missing,
        wrong=wrong,
        accuracy=accuracy,
    )


@dataclass(frozen=True)
class FinalStabilityReport:
    """Final 转写稳定性：重复、冲突、时间戳回退、片段重叠与乱序。"""

    total: int
    duplicates: int
    conflicts: int
    timestamp_regressions: int
    overlaps: int
    out_of_order: int

    @property
    def clean(self) -> bool:
        return not (self.conflicts or self.timestamp_regressions or self.overlaps or self.out_of_order)

    def to_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "duplicates": self.duplicates,
            "conflicts": self.conflicts,
            "timestampRegressions": self.timestamp_regressions,
            "overlaps": self.overlaps,
            "outOfOrder": self.out_of_order,
            "clean": self.clean,
        }


def final_stability(finals: Sequence[dict]) -> FinalStabilityReport:
    """分析 final 事件序列（按到达顺序）的稳定性。

    事件字段支持 camelCase 与 snake_case：segmentId/segment_id、text、
    startTsNs/start_ts_ns、endTsNs/end_ts_ns。
    """
    seen: dict[str, tuple[str, int]] = {}
    duplicates = conflicts = regressions = overlaps = out_of_order = 0
    last_start: int | None = None
    last_end = 0
    last_segment: str | None = None
    for item in finals:
        segment = str(item.get("segmentId") or item.get("segment_id") or "")
        text = str(item.get("text") or "")
        start = int(item.get("startTsNs") or item.get("start_ts_ns") or 0)
        end = int(item.get("endTsNs") or item.get("end_ts_ns") or 0)
        previous = seen.get(segment)
        if previous is not None:
            if previous[0] == text:
                duplicates += 1
            else:
                conflicts += 1
            if end < previous[1]:
                regressions += 1
        seen[segment] = (text, end)
        if last_start is not None:
            if start < last_start:
                out_of_order += 1
            if segment != last_segment and start < last_end:
                overlaps += 1
        last_start, last_end, last_segment = start, end, segment
    return FinalStabilityReport(
        total=len(finals),
        duplicates=duplicates,
        conflicts=conflicts,
        timestamp_regressions=regressions,
        overlaps=overlaps,
        out_of_order=out_of_order,
    )


@dataclass(frozen=True)
class ProviderEvalReport:
    """单个 ASR Provider 的评测结果（合成/离线样本；真实 Provider 需真实 Key）。"""

    provider: str
    samples: int
    cer_micro: float
    wer_micro: float
    term_accuracy: float
    numeric_accuracy: float
    partial_stability: float
    final_latency_p50_ms: float
    final_latency_p95_ms: float

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "samples": self.samples,
            "cerMicro": self.cer_micro,
            "werMicro": self.wer_micro,
            "termAccuracy": self.term_accuracy,
            "numericAccuracy": self.numeric_accuracy,
            "partialStability": self.partial_stability,
            "finalLatencyP50Ms": self.final_latency_p50_ms,
            "finalLatencyP95Ms": self.final_latency_p95_ms,
        }


def evaluate_asr_provider(provider: str, samples: Sequence[dict]) -> ProviderEvalReport:
    """对某 Provider 的样本列表计算统一指标。

    样本字段：reference、hypothesis、terms（可选）、partials（可选，partial 文本序列）、
    finalLatencyMs（可选）、category（可选）。
    """
    scores: list[SampleScore] = []
    term_scores: list[float] = []
    numeric_scores: list[float] = []
    stability_scores: list[float] = []
    latencies: list[float] = []
    for index, sample in enumerate(samples):
        reference = str(sample.get("reference") or "")
        hypothesis = str(sample.get("hypothesis") or "")
        scores.append(
            score_sample(
                sample_id=str(sample.get("id") or index),
                category=str(sample.get("category") or "default"),
                reference=reference,
                hypothesis=hypothesis,
            )
        )
        if sample.get("terms"):
            term_scores.append(term_accuracy(reference, hypothesis, list(sample["terms"])).accuracy)
        numeric_scores.append(numeric_accuracy(reference, hypothesis).accuracy)
        if sample.get("partials"):
            stability_scores.append(partial_stability(list(sample["partials"])).stability)
        if sample.get("finalLatencyMs") is not None:
            latencies.append(float(sample["finalLatencyMs"]))
    aggregated = aggregate(scores)

    def mean(values: list[float]) -> float:
        return round(sum(values) / len(values), 4) if values else 1.0

    return ProviderEvalReport(
        provider=provider,
        samples=len(samples),
        cer_micro=aggregated.cer_micro,
        wer_micro=aggregated.wer_micro,
        term_accuracy=mean(term_scores),
        numeric_accuracy=mean(numeric_scores),
        partial_stability=mean(stability_scores),
        final_latency_p50_ms=round(percentile(latencies, 50), 1) if latencies else 0.0,
        final_latency_p95_ms=round(percentile(latencies, 95), 1) if latencies else 0.0,
    )


def compare_providers(results: dict[str, Sequence[dict]]) -> dict[str, dict[str, object]]:
    """对比多个 Provider（含可选本地/模拟 Provider）；无真实 Key 的 Provider 标记 BLOCKED 由调用方负责。"""
    return {
        name: evaluate_asr_provider(name, samples).to_dict() for name, samples in results.items()
    }


def aggregate(scores: Iterable[SampleScore]) -> AggregateScore:
    items = list(scores)
    scored = [item for item in items if normalize_text(item.reference)]
    empty = [item for item in items if not normalize_text(item.reference)]
    total_cer_errors = sum(item.cer_counts.errors for item in scored)
    total_cer_reference = sum(item.cer_counts.reference_length for item in scored)
    total_wer_errors = sum(item.wer_counts.errors for item in scored)
    total_wer_reference = sum(item.wer_counts.reference_length for item in scored)

    categories: dict[str, dict[str, float]] = {}
    for category in sorted({item.category for item in scored}):
        subset = [item for item in scored if item.category == category]
        errors = sum(item.cer_counts.errors for item in subset)
        reference = sum(item.cer_counts.reference_length for item in subset)
        categories[category] = {
            "samples": len(subset),
            "cerMicro": round(errors / reference, 4) if reference else 0.0,
            "cerMacro": round(sum(item.cer for item in subset) / len(subset), 4),
        }

    return AggregateScore(
        sample_count=len(items),
        scored_samples=len(scored),
        empty_reference_samples=len(empty),
        hallucinations=sum(1 for item in empty if item.hallucination),
        cer_micro=round(total_cer_errors / total_cer_reference, 4) if total_cer_reference else 0.0,
        wer_micro=round(total_wer_errors / total_wer_reference, 4) if total_wer_reference else 0.0,
        cer_macro=round(sum(item.cer for item in scored) / len(scored), 4) if scored else 0.0,
        wer_macro=round(sum(item.wer for item in scored) / len(scored), 4) if scored else 0.0,
        total_cer_errors=total_cer_errors,
        total_cer_reference=total_cer_reference,
        total_wer_errors=total_wer_errors,
        total_wer_reference=total_wer_reference,
        per_category=categories,
    )
