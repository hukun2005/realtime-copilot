"""V2.1 阶段二：AI 回答真实性门禁、流式风险状态、结构化质量评估与评测集。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path

from copilot_core.answering import (
    AnswerQualityChecker,
    AnswerRuntime,
    assess_answer,
    evaluate_gate,
    extract_personal_claims,
    to_protocol,
)
from copilot_core.answering.truthfulness import EvidenceLevel
from copilot_core.detection import (
    AnswerContext,
    Question,
    QuestionState,
    QuestionTopic,
    QuestionType,
    build_answer_messages,
)
from copilot_core.evaluation import evaluate_truthfulness


def _question(text: str, question_type: QuestionType, topic: QuestionTopic) -> Question:
    return Question(
        id="q_test_001",
        text=text,
        normalized_text=text,
        question_type=question_type,
        confidence=0.9,
        source="loopback",
        segment_id="seg_test",
        state=QuestionState.CONFIRMED,
        topic=topic.value,
        topic_confidence=0.9,
    )


DATASET = Path(__file__).resolve().parents[3] / "evaluation" / "dataset" / "truthfulness_v2.jsonl"


def _context(case: dict) -> AnswerContext:
    evidence = [item["content"] for item in case.get("evidence", [])]
    provenance = [{"provenance": item["provenance"]} for item in case.get("evidence", [])]
    base = AnswerContext(
        question_id=case["id"],
        question_text=case["question"],
        question_type=QuestionType(case["questionType"]),
        question_topic=case.get("topic", "general"),
        resume_summary=case.get("resumeSummary", ""),
        project_evidence=tuple(evidence),
        evidence_provenance=tuple(provenance),
    )
    gate = evaluate_gate(base)
    return dataclasses.replace(
        base,
        personal_experience=gate.personal,
        evidence_level=gate.level.value,
    )


def _load_cases() -> list[dict]:
    cases = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]
    for case in cases:
        case["_context"] = _context(case)
    return cases


def test_evidence_gate_levels_match_dataset() -> None:
    for case in _load_cases():
        gate = evaluate_gate(case["_context"])
        assert gate.level.value == case["expectedLevel"], case["id"]
        assert gate.level is EvidenceLevel(case["expectedLevel"]), case["id"]


def test_truthfulness_dataset_metrics() -> None:
    cases = _load_cases()
    metrics = evaluate_truthfulness(
        cases,
        assessor=lambda case: assess_answer(case["answer"], case["_context"]),
    )
    result = metrics.to_dict()
    assert result["total"] == len(cases)
    assert result["fabricationLeakRate"] == 0, result
    assert result["contributionMisjudgmentRate"] == 0, result
    assert result["correctDowngradeRate"] == 1.0, result
    assert result["offTopicRate"] == 1.0, result
    assert result["falseSafeRate"] == 0, result
    assert result["falseUnsupportedRate"] == 0, result
    assert result["evidenceCitationAccuracy"] >= 0.9, result


def test_claim_extraction_is_sentence_level() -> None:
    claims = extract_personal_claims("闭包是函数和词法作用域的组合。我负责订单模块开发。我们团队做了性能优化。")
    assert claims == ("我负责订单模块开发", "我们团队做了性能优化")
    assert extract_personal_claims("闭包可以访问外层变量。") == ()


def test_prompt_injects_evidence_level_and_allowed_scope() -> None:
    contexts = {
        "A": AnswerContext(
            question_id="q_prompt",
            question_text="你在项目里负责什么？",
            question_type=QuestionType.PROJECT,
            question_topic="project_experience",
            project_evidence=("负责订单模块后端开发",),
            evidence_provenance=({"provenance": "user_confirmed"},),
            personal_experience=True,
            evidence_level="A",
        ),
        "B": AnswerContext(
            question_id="q_prompt",
            question_text="你在项目里负责什么？",
            question_type=QuestionType.PROJECT,
            question_topic="project_experience",
            project_evidence=("简历记录：智能进销存系统后端开发",),
            evidence_provenance=({"provenance": "resume"},),
            personal_experience=True,
            evidence_level="B",
        ),
        "C": AnswerContext(
            question_id="q_prompt",
            question_text="你在项目里负责什么？",
            question_type=QuestionType.PROJECT,
            question_topic="project_experience",
            project_evidence=("def create_order(): 订单创建",),
            evidence_provenance=({"provenance": "code_inferred"},),
            personal_experience=True,
            evidence_level="C",
        ),
        "NONE": AnswerContext(
            question_id="q_prompt",
            question_text="你在项目里负责什么？",
            question_type=QuestionType.PROJECT,
            question_topic="project_experience",
            personal_experience=True,
            evidence_level="NONE",
        ),
        "D": AnswerContext(
            question_id="q_prompt",
            question_text="什么是闭包？",
            question_type=QuestionType.TECHNICAL,
            question_topic="technical_knowledge",
            personal_experience=False,
            evidence_level="D",
        ),
    }
    for level, context in contexts.items():
        messages = build_answer_messages(context)
        system = messages[0]["content"]
        user = messages[1]["content"]
        assert f"当前证据等级：{level}" in system
        assert f"证据等级：{level}" in user
        assert "允许使用的事实范围" in user
    assert "不能直接说是候选人本人亲自完成" in build_answer_messages(contexts["C"])[0]["content"]
    assert "不得编造项目经历" in build_answer_messages(contexts["NONE"])[0]["content"]
    assert "通用技术知识（不得包装成个人经历、项目成果或职责）" in build_answer_messages(contexts["D"])[1]["content"]


def test_structured_quality_report_fields() -> None:
    cases = {case["id"]: case for case in _load_cases()}
    checker = AnswerQualityChecker()

    unsafe = checker.check(cases["truth_005"]["answer"], cases["truth_005"]["_context"])
    assert "unverified_metric" in unsafe.issues
    assert unsafe.risk_state == "unsupported"
    assert unsafe.factual_risk == 1.0
    assert 0.0 < unsafe.verbosity_score <= 1.0
    assert any("technical_not_checked" in item for item in unsafe.warnings)
    assert unsafe.suggestions
    payload = unsafe.to_dict()
    for key in (
        "relevanceScore",
        "evidenceCoverage",
        "factualRisk",
        "technicalRisk",
        "verbosityScore",
        "warnings",
        "riskState",
    ):
        assert key in payload

    safe = checker.check(cases["truth_004"]["answer"], cases["truth_004"]["_context"])
    assert safe.ok is True
    assert safe.risk_state == "safe"
    assert safe.evidence_level == "A"
    assert safe.evidence_coverage == 1.0
    assert safe.factual_risk <= 0.5

    review = checker.check(cases["truth_003"]["answer"], cases["truth_003"]["_context"])
    assert review.ok is True  # 无硬性问题，但风险状态为需核实
    assert review.risk_state == "reviewing"
    assert review.factual_risk == 0.5
    assert any("needs_user_confirmation" in item for item in review.warnings)


class Recorder:
    def __init__(self) -> None:
        self.events = []
        self.done = asyncio.Event()

    async def publish(self, event) -> None:
        self.events.append(event)
        if event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
            self.done.set()


class ChunkProvider:
    def __init__(self, chunks: tuple[str, ...]) -> None:
        self.chunks = chunks

    async def stream(self, *, question, context):
        for chunk in self.chunks:
            yield chunk


async def _run_risk(chunks: tuple[str, ...], context: AnswerContext):
    recorder = Recorder()
    runtime = AnswerRuntime(
        provider=ChunkProvider(chunks),
        publish=recorder.publish,
        quality_checker=AnswerQualityChecker(),
        context_factory=lambda question, project_id: context,
    )
    question = _question(
        context.question_text,
        context.question_type,
        QuestionTopic(context.question_topic),
    )
    await runtime.submit_question(question, session_id="sess_risk_0001", dedupe=False)
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    await runtime.close()
    return recorder.events


async def test_streaming_risk_never_marks_safe_before_completion() -> None:
    context = _context(
        {
            "id": "risk_a",
            "question": "你在智能进销存项目里负责什么？",
            "questionType": "project",
            "topic": "project_experience",
            "evidence": [
                {"content": "智能进销存系统后端开发，负责订单与库存模块，使用 Python 与 FastAPI", "provenance": "user_confirmed"}
            ],
        }
    )
    events = await _run_risk(("我负责", "订单和库存模块", "的后端开发。"), context)
    for event in events:
        to_protocol(event)  # 协议校验（含 risk/riskReasons 字段）
    started = events[0]
    assert started.type == "answer.started"
    assert started.payload["risk"] == "reviewing"
    deltas = [event for event in events if event.type == "answer.delta"]
    assert deltas
    # 流式阶段绝不能提前标记 safe
    assert all(event.payload["risk"] in ("reviewing", "unsupported") for event in deltas)
    assert deltas[0].payload["risk"] == "reviewing"
    completed = events[-1]
    assert completed.type == "answer.completed"
    assert completed.payload["risk"] == "safe"
    assert completed.payload["riskReasons"] == []


async def test_streaming_risk_flags_fabricated_personal_claim_and_caveat() -> None:
    context = _context(
        {
            "id": "risk_none",
            "question": "你在项目里负责什么？",
            "questionType": "project",
            "topic": "project_experience",
            "evidence": [],
        }
    )
    events = await _run_risk(("我负责后端开发，", "把接口性能提升了 50%。"), context)
    for event in events:
        to_protocol(event)
    completed = events[-1]
    assert completed.type == "answer.completed"
    assert completed.payload["risk"] == "unsupported"
    assert completed.payload["riskReasons"]
    assert "提示" in completed.payload["answer"]
    # 流式过程中一旦检测到无证据个人陈述，后续 delta 即带 unsupported
    deltas = [event for event in events if event.type == "answer.delta"]
    assert any(event.payload["risk"] == "unsupported" for event in deltas)


async def test_streaming_risk_marks_resume_only_claim_reviewing() -> None:
    context = _context(
        {
            "id": "risk_b",
            "question": "你在智能进销存项目里负责什么？",
            "questionType": "project",
            "topic": "project_experience",
            "evidence": [
                {"content": "智能进销存系统：担任后端开发，使用 Python 和 Vue3 开发，支持 3 家门店使用", "provenance": "resume"}
            ],
        }
    )
    events = await _run_risk(("我负责后端接口开发。",), context)
    for event in events:
        to_protocol(event)
    completed = events[-1]
    assert completed.type == "answer.completed"
    assert completed.payload["risk"] == "reviewing"
    assert any("needs_user_confirmation" in item for item in completed.payload["riskReasons"])
    assert "提示" not in completed.payload["answer"]  # 未硬性失败，不加 caveat，但风险状态为需核实


async def test_failed_answer_reports_failed_risk() -> None:
    context = _context(
        {
            "id": "risk_fail",
            "question": "什么是闭包？",
            "questionType": "technical",
            "topic": "technical_knowledge",
            "evidence": [],
        }
    )

    class BoomProvider:
        async def stream(self, *, question, context):
            raise RuntimeError("provider down")
            yield ""

    recorder = Recorder()
    runtime = AnswerRuntime(
        provider=BoomProvider(),
        publish=recorder.publish,
        context_factory=lambda question, project_id: context,
    )
    question = _question("什么是闭包？", QuestionType.TECHNICAL, QuestionTopic.TECHNICAL_KNOWLEDGE)
    await runtime.submit_question(question, session_id="sess_fail_0001", dedupe=False)
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    failed = [event for event in recorder.events if event.type == "answer.failed"]
    assert failed and failed[0].payload["risk"] == "failed"
    to_protocol(failed[0])
    assert runtime.status(failed[0].request_id)["risk"] == "failed"
    await runtime.close()
