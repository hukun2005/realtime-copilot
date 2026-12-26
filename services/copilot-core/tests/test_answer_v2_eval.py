"""V2 回答引擎评测集：每条样本校验预期行为，而不是只验证 API 返回 200。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from copilot_core.answering import AnswerQualityChecker, AnswerRuntime, RagContextBuilder
from copilot_core.detection import (
    AnswerContext,
    QuestionEngine,
    QuestionType,
    build_answer_messages,
    resolve_style,
)
from copilot_core.github import GitHubStore
from copilot_core.github.client import Repository
from copilot_core.knowledge import KnowledgeChunk, KnowledgeStore, build_profile
from copilot_core.resume import ResumeProject, ResumeStore
from copilot_core.storage import close, open_database

ROOT = Path(__file__).resolve().parents[3]
DATASET = ROOT / "evaluation" / "dataset" / "answer_v2.jsonl"

REQUIRED_CATEGORIES = {
    "technical",
    "project",
    "followup",
    "missing_evidence",
    "resume_github_conflict",
    "mixed",
    "long",
    "ambiguous",
    "hr",
    "behavioral",
    "system_design",
    "algorithm",
    "english",
    "code",
}


def load_cases() -> list[dict]:
    lines = [line for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def test_dataset_covers_required_categories_and_has_expected_behaviour() -> None:
    cases = load_cases()
    assert len(cases) >= 18
    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids))
    assert {case["category"] for case in cases} >= REQUIRED_CATEGORIES
    for case in cases:
        assert case["question"].strip()
        assert case["expected"], case["id"]
        # 每条样本都必须有预期行为，而不是只有 HTTP 状态
        assert any(
            key in case["expected"]
            for key in ("questionType", "requiresProjectEvidence", "requiresProvenanceSeparation", "requiresParent")
        )


def test_detection_expectations_on_dataset() -> None:
    for case in load_cases():
        engine = QuestionEngine(generation=1)
        expected = case["expected"]
        if case.get("parent"):
            parent, _ = engine.ingest_final(
                segment_id="parent", source="loopback", text=case["parent"]
            )
            assert parent is not None
        question, detection = engine.ingest_final(
            segment_id="seg", source="loopback", text=case["question"]
        )
        assert detection is not None and question is not None, case["id"]
        assert detection.is_question is True, case["id"]
        assert detection.question_type.value == expected["questionType"], case["id"]
        if "topic" in expected:
            assert detection.topic.value == expected["topic"], case["id"]
        if "language" in expected:
            assert detection.language == expected["language"], case["id"]
        assert question.text == case["question"], f"{case['id']} 原始问题不得丢失"
        if expected.get("requiresParent"):
            assert question.parent_id is not None, case["id"]


async def test_followup_case_inherits_parent_and_previous_answer() -> None:
    case = next(item for item in load_cases() if item["id"] == "ans_012")
    engine = QuestionEngine(generation=1)
    parent, _ = engine.ingest_final(segment_id="p", source="loopback", text=case["parent"])
    assert parent is not None

    class Recorder:
        def __init__(self) -> None:
            self.done = asyncio.Event()
            self.events = []

        async def publish(self, event) -> None:
            self.events.append(event)
            if event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
                self.done.set()

    class Provider:
        def __init__(self) -> None:
            self.contexts = []

        async def stream(self, *, question, context):
            self.contexts.append(context)
            if len(self.contexts) == 1:
                yield "因为 Redis 适合做缓存和会话存储。"
            else:
                yield "可以启用持久化和主从切换，降级到本地缓存。"

    recorder = Recorder()
    provider = Provider()
    runtime = AnswerRuntime(provider=provider, publish=recorder.publish)
    await runtime.submit_question(parent, session_id="s")
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    recorder.done.clear()
    follow, _ = engine.ingest_final(segment_id="f", source="loopback", text=case["question"])
    assert follow is not None and follow.parent_id == parent.id
    await runtime.submit_question(follow, session_id="s")
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    context = provider.contexts[-1]
    assert context.parent_question == case["parent"]
    assert context.previous_answer == "因为 Redis 适合做缓存和会话存储。"
    assert context.follow_up_chain == (case["parent"],)
    messages = build_answer_messages(context)
    assert case["parent"] in messages[1]["content"]
    await runtime.close()


def test_missing_evidence_and_provenance_separation_expectations(tmp_path: Path) -> None:
    connection = open_database(tmp_path / "eval.db")
    try:
        store = KnowledgeStore(connection)
        missing_case = next(item for item in load_cases() if item["id"] == "ans_014")
        engine = QuestionEngine(generation=1)
        question, _ = engine.ingest_final(
            segment_id="m", source="loopback", text=missing_case["question"]
        )
        assert question is not None
        context = RagContextBuilder(store).build(question, None)
        assert "project_evidence" in context.missing
        messages = build_answer_messages(context)
        assert "无项目证据" in messages[1]["content"]
        assert "不得编造" in messages[0]["content"]
        # 无证据时声称“我负责…”必须被质量检查拦截
        report = AnswerQualityChecker().check("我负责这个项目的链上撮合模块。", context)
        assert "unsupported_personal_claim" in report.issues

        # 简历与 GitHub 信息不一致：分别保留 [简历] 与 [代码推断] 来源标记
        resumes = ResumeStore(connection)
        resume = resumes.create(
            name="张三",
            file_name="cv.docx",
            file_hash="h",
            raw_text="张三\n项目经历\n智能进销存系统\n- 前端使用 Pinia 做状态管理",
        )
        project = ResumeProject(
            id="rp_eval",
            resume_id=resume.id,
            project_name="智能进销存系统",
            description="前端使用 Pinia 做状态管理",
            role="前端开发",
            tech_stack=["Vue3", "Pinia"],
            source_location="L4",
        )
        resumes.add_project(resume.id, project)
        resumes.set_active(resume.id)
        github = GitHubStore(connection)
        repo_id = github.upsert_repository(
            Repository(
                full_name="hukun2005/erp",
                private=False,
                description="ERP",
                language="TypeScript",
                html_url="https://github.com/hukun2005/erp",
                default_branch="main",
                pushed_at="2025-01-01T00:00:00Z",
            )
        )
        github.link(project_id=project.id, repository_id=repo_id, score=1.0, reason="name", state="CONFIRMED")
        store.add(
            KnowledgeChunk(
                chunk_id="kc_vuex",
                project_id=project.id,
                repository_id=repo_id,
                commit_sha="abc",
                source_type="analysis",
                file_path="src/store/index.ts",
                language="typescript",
                symbol_name="useUserStore",
                start_line=1,
                end_line=20,
                content="前端状态管理使用 Vuex 的 createStore 管理用户状态",
            )
        )
        conflict_case = next(item for item in load_cases() if item["id"] == "ans_018")
        conflict_q, _ = engine.ingest_final(
            segment_id="c", source="loopback", text=conflict_case["question"]
        )
        assert conflict_q is not None
        conflict_ctx = RagContextBuilder(store, profile_provider=lambda: build_profile(connection)).build(
            conflict_q, project.id
        )
        joined = "\n".join(conflict_ctx.project_evidence)
        assert "[简历]" in joined and "[代码推断]" in joined
        provenances = {item["provenance"] for item in conflict_ctx.evidence_provenance}
        assert {"resume", "code_inferred"} <= provenances
        prompt = build_answer_messages(conflict_ctx)
        assert "不能直接当成候选人本人独立完成的经历" in prompt[0]["content"]
        assert "Vuex" in prompt[1]["content"] and "Pinia" in prompt[1]["content"]
    finally:
        close(connection)


def test_style_and_language_expectations_on_dataset() -> None:
    for case in load_cases():
        expected = case["expected"]
        context = AnswerContext(
            question_id=case["id"],
            question_text=case["question"],
            question_type=QuestionType(expected["questionType"]),
            question_topic=expected.get("topic", "general"),
            language=expected.get("language", "zh"),
            answer_style_key="star" if case["category"] == "behavioral" else "natural",
        )
        messages = build_answer_messages(context)
        system = messages[0]["content"]
        if expected.get("language") == "en":
            assert "用英文回答" in system, case["id"]
        else:
            assert "自然口语中文" in system, case["id"]
        if expected.get("structure") == "scenario":
            assert "系统设计" in system or "情景" in system, case["id"]
        if case["category"] == "behavioral":
            assert resolve_style("star").instruction in system, case["id"]
