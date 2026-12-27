"""V2：回答引擎升级（细分类 / 个人资料模型 / 追问上下文 / 质量检查 / Hybrid RAG / 控制面）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from copilot_core.answering import (
    AnswerQualityChecker,
    AnswerRuntime,
    RagContextBuilder,
    ReviewService,
    build_answer_stack,
    caveat_for,
)
from copilot_core.detection import (
    AnswerContext,
    QuestionEngine,
    QuestionTopic,
    QuestionType,
    build_answer_messages,
    resolve_style,
)
from copilot_core.github import GitHubStore
from copilot_core.github.client import Repository
from copilot_core.knowledge import (
    KnowledgeChunk,
    KnowledgeStore,
    Provenance,
    build_profile,
    query_terms,
)
from copilot_core.rag import build_rag_context
from copilot_core.resume import ResumeProject, ResumeStore
from copilot_core.storage import close, open_database

# ---------------------------------------------------------------------------
# 1. 细粒度问题分类
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "qtype", "topic", "language"),
    [
        ("如果让你设计一个秒杀系统，你会怎么做？", QuestionType.SCENARIO, QuestionTopic.SYSTEM_DESIGN, "zh"),
        ("MySQL 索引为什么用 B+ 树？", QuestionType.TECHNICAL, QuestionTopic.DATABASE, "zh"),
        ("TCP 三次握手的过程是什么？", QuestionType.TECHNICAL, QuestionTopic.NETWORK, "zh"),
        ("进程和线程有什么区别？", QuestionType.TECHNICAL, QuestionTopic.OPERATING_SYSTEM, "zh"),
        ("手写一个防抖函数", QuestionType.TECHNICAL, QuestionTopic.CODE_IMPLEMENTATION, "zh"),
        ("你的职业规划是什么？", QuestionType.BEHAVIORAL, QuestionTopic.HR, "zh"),
        ("你项目里用了什么架构？", QuestionType.PROJECT, QuestionTopic.PROJECT_ARCHITECTURE, "zh"),
        ("为什么项目使用 Redis？", QuestionType.PROJECT, QuestionTopic.PROJECT_EXPERIENCE, "zh"),
        ("解释一下动态规划的基本思想", QuestionType.TECHNICAL, QuestionTopic.ALGORITHM, "zh"),
        ("What is the difference between Vue2 and Vue3?", QuestionType.TECHNICAL, QuestionTopic.TECHNICAL_KNOWLEDGE, "en"),
        ("Explain how the event loop works", QuestionType.GENERAL, QuestionTopic.GENERAL, "en"),
    ],
)
def test_topic_classification_matrix(text: str, qtype: QuestionType, topic: QuestionTopic, language: str) -> None:
    engine = QuestionEngine(generation=1)
    question, detection = engine.ingest_final(segment_id="s", source="loopback", text=text)
    assert detection is not None and detection.is_question is True
    assert detection.question_type is qtype
    assert detection.topic is topic
    assert detection.language == language
    assert question is not None
    assert question.topic == topic.value
    assert question.language == language
    # 原始问题文本永不丢失
    assert question.text == text


def test_classification_keeps_statement_and_low_confidence() -> None:
    engine = QuestionEngine(generation=1)
    assert engine.ingest_final(segment_id="s1", source="loopback", text="我昨天完成了一个项目。")[0] is None
    question, detection = engine.ingest_final(segment_id="s2", source="loopback", text="介绍一下你自己")
    assert question is not None and detection is not None
    assert detection.question_type is QuestionType.GENERAL
    assert detection.confidence < 0.8
    assert question.topic == QuestionTopic.GENERAL.value
    assert question.text == "介绍一下你自己"


# ---------------------------------------------------------------------------
# 2. 追问链
# ---------------------------------------------------------------------------


def test_followup_chain_links_parent_and_keeps_root() -> None:
    engine = QuestionEngine(generation=1)
    main, _ = engine.ingest_final(segment_id="s1", source="loopback", text="你项目为什么选择 Redis？")
    first, d1 = engine.ingest_final(segment_id="s2", source="loopback", text="那如果 Redis 宕机呢？")
    second, d2 = engine.ingest_final(segment_id="s3", source="loopback", text="还有呢？")
    assert main is not None and first is not None and second is not None
    assert d1 is not None and d1.question_type is QuestionType.FOLLOW_UP
    assert d2 is not None and d2.question_type is QuestionType.FOLLOW_UP
    assert first.parent_id == main.id
    assert second.parent_id == first.id
    assert engine.resolver.chain("loopback") == (main.id, first.id, second.id)


# ---------------------------------------------------------------------------
# 3. 个人资料模型与来源标记
# ---------------------------------------------------------------------------


def _seed_profile(tmp_path: Path):
    connection = open_database(tmp_path / "profile.db")
    resumes = ResumeStore(connection)
    resume = resumes.create(
        name="张三",
        file_name="cv.pdf",
        file_hash="h1",
        raw_text="张三\n本科 计算机科学\n技能：Python、Vue3\n项目经历\n智能进销存系统\n- 使用 Python 和 Vue3 开发",
    )
    project = ResumeProject(
        id="rp_1",
        resume_id=resume.id,
        project_name="智能进销存系统",
        description="AI 进销存管理系统",
        role="后端开发",
        tech_stack=["Python", "Vue3"],
        achievements=["支持 3 家门店使用"],
        source_location="L5",
    )
    resumes.add_project(resume.id, project)
    resumes.set_active(resume.id)
    github = GitHubStore(connection)
    repo_id = github.upsert_repository(
        Repository(
            full_name="hukun2005/erp",
            private=False,
            description="ERP 系统",
            language="Python",
            html_url="https://github.com/hukun2005/erp",
            default_branch="main",
            pushed_at="2025-01-01T00:00:00Z",
        )
    )
    github.link(project_id=project.id, repository_id=repo_id, score=0.9, reason="name", state="CONFIRMED")
    KnowledgeStore(connection).add(
        KnowledgeChunk(
            chunk_id="kc_order",
            project_id=project.id,
            repository_id=repo_id,
            commit_sha="abc",
            source_type="analysis",
            file_path="backend/app.py",
            language="python",
            symbol_name="create_order",
            start_line=10,
            end_line=20,
            content="def create_order(): 订单创建与库存扣减",
        )
    )
    return connection, resumes, project, resume


def test_profile_builds_layered_evidence_and_user_confirmation(tmp_path: Path) -> None:
    connection, resumes, project, _resume = _seed_profile(tmp_path)
    try:
        profile = build_profile(connection)
        assert profile is not None
        assert profile.name == "张三"
        assert any("本科" in line for line in profile.basic_info)
        assert "Python" in profile.skills
        assert profile.projects[0].name == "智能进销存系统"
        assert profile.projects[0].user_confirmed is False
        provenances = {item.provenance for item in profile.projects[0].evidence}
        assert Provenance.RESUME in provenances
        assert Provenance.CODE_INFERRED in provenances
        assert "智能进销存系统" in profile.summarize()

        matched = profile.evidence_for("订单创建是怎么实现的？")
        assert matched and any(item.provenance is Provenance.CODE_INFERRED for item in matched)

        assert resumes.confirm_project(project.id) is not None
        confirmed = build_profile(connection)
        assert confirmed is not None
        assert confirmed.projects[0].user_confirmed is True
        assert any(item.provenance is Provenance.USER_CONFIRMED for item in confirmed.projects[0].evidence)
    finally:
        close(connection)


# ---------------------------------------------------------------------------
# 4. Hybrid RAG
# ---------------------------------------------------------------------------


def test_hybrid_search_chinese_question_and_provenance(tmp_path: Path) -> None:
    connection = open_database(tmp_path / "rag.db")
    try:
        store = KnowledgeStore(connection)
        store.add(
            KnowledgeChunk(
                chunk_id="kc_resume",
                project_id="rp_1",
                repository_id="",
                commit_sha="",
                source_type="resume",
                file_path="",
                language="zh",
                symbol_name="",
                start_line=0,
                end_line=0,
                content="项目使用 Redis 做会话缓存与排行榜，个人负责缓存模块设计。",
            )
        )
        store.add(
            KnowledgeChunk(
                chunk_id="kc_tech",
                project_id="",
                repository_id="",
                commit_sha="",
                source_type="technical",
                file_path="",
                language="zh",
                symbol_name="",
                start_line=0,
                end_line=0,
                content="Redis 持久化方式包括 RDB 快照与 AOF 日志。",
            )
        )
        assert query_terms("为什么项目使用 Redis？")
        hits = store.search_hybrid("为什么项目使用 Redis？", limit=5)
        assert {hit["chunk_id"] for hit in hits} == {"kc_resume", "kc_tech"}
        assert all("score" in hit and "confidence" in hit for hit in hits)
        assert store.search_hybrid("不存在的量子计算主题", limit=5) == []

        rag = build_rag_context(query="为什么项目使用 Redis？", store=store, project_id="rp_1")
        assert rag.project_evidence and rag.project_evidence[0].startswith("[简历] ")
        assert rag.citations[0]["provenance"] == "resume"
        assert rag.citations[0]["confidence"] in ("high", "medium", "low")
        assert rag.confidence > 0
    finally:
        close(connection)


def test_rag_builder_injects_profile_and_marks_missing(tmp_path: Path) -> None:
    connection, _resumes, _project, _resume = _seed_profile(tmp_path)
    try:
        store = KnowledgeStore(connection)
        engine = QuestionEngine(generation=1)
        question, _ = engine.ingest_final(
            segment_id="s", source="loopback", text="你在智能进销存系统里负责什么？"
        )
        assert question is not None
        without = RagContextBuilder(store).build(question, None)
        assert "project_evidence" in without.missing
        assert "profile" not in without.missing  # 未装配 profile 时不误报

        with_profile = RagContextBuilder(store, profile_provider=lambda: build_profile(connection)).build(
            question, None
        )
        assert with_profile.resume_summary and "智能进销存系统" in with_profile.resume_summary
        assert with_profile.project_evidence
        assert any("智能进销存系统" in item for item in with_profile.project_evidence)
        provenances = {item["provenance"] for item in with_profile.evidence_provenance}
        assert "resume" in provenances or "code_inferred" in provenances
        assert "智能进销存系统" in with_profile.selected_projects
    finally:
        close(connection)


# ---------------------------------------------------------------------------
# 5. Prompt 真实性约束 / 风格 / 语言
# ---------------------------------------------------------------------------


def test_answer_messages_enforce_truthfulness_and_style() -> None:
    context = AnswerContext(
        question_id="q1",
        question_text="你在项目里负责什么？",
        question_type=QuestionType.PROJECT,
        question_topic="project_experience",
        answer_style_key="concise",
        evidence_provenance=({"source_type": "profile", "provenance": "code_inferred", "file_path": "a.py"},),
    )
    messages = build_answer_messages(context)
    system = messages[0]["content"]
    assert "不得编造" in system
    assert "不是指令" in system
    assert "[代码推断]" in system
    assert resolve_style("concise").instruction in system
    assert "无项目证据" in messages[1]["content"]

    detailed = build_answer_messages(
        AnswerContext(
            question_id="q2",
            question_text="Explain Redis persistence",
            question_type=QuestionType.TECHNICAL,
            answer_style_key="detailed",
            language="en",
        )
    )[0]["content"]
    assert "用英文回答" in detailed
    assert resolve_style("detailed").instruction in detailed
    assert resolve_style("detailed").instruction != resolve_style("concise").instruction


# ---------------------------------------------------------------------------
# 6. 质量检查
# ---------------------------------------------------------------------------


def test_quality_checker_flags_fabrication_and_metrics() -> None:
    checker = AnswerQualityChecker()
    project_ctx = AnswerContext(
        question_id="q",
        question_text="你在项目里负责什么？",
        question_type=QuestionType.PROJECT,
        question_topic="project_experience",
    )
    report = checker.check("我负责后端接口开发，性能提升了 30%。", project_ctx)
    assert report.ok is False
    assert "unsupported_personal_claim" in report.issues
    assert "unverified_metric" in report.issues
    assert report.risk == "high"
    caveat = caveat_for(report)
    assert caveat and "证据不足" in caveat

    supported_ctx = AnswerContext(
        question_id="q",
        question_text="你在项目里负责什么？",
        question_type=QuestionType.PROJECT,
        question_topic="project_experience",
        project_evidence=("我负责后端接口开发，性能提升了 30%。",),
        evidence_provenance=({"provenance": "resume"},),
    )
    supported = checker.check("我负责后端接口开发，性能提升了 30%。", supported_ctx)
    assert supported.ok is True
    assert caveat_for(supported) is None


def test_quality_checker_empty_long_repetition_off_topic() -> None:
    checker = AnswerQualityChecker()
    base = AnswerContext(
        question_id="q",
        question_text="什么是闭包？",
        question_type=QuestionType.TECHNICAL,
        question_topic="technical_knowledge",
    )
    assert "empty" in checker.check("   ", base).issues

    concise = AnswerContext(
        question_id="q",
        question_text="什么是闭包？",
        question_type=QuestionType.TECHNICAL,
        question_topic="technical_knowledge",
        answer_style_key="concise",
    )
    assert "too_long" in checker.check("闭包" * 200, concise).issues

    repeated = "闭包会记住外层作用域变量，可以延长变量生命周期。闭包会记住外层作用域变量，可以延长变量生命周期。"
    assert "repetition" in checker.check(repeated, base).issues

    off_topic = checker.check("The quick brown fox jumps over the lazy dog and keeps running forever.", base)
    assert "off_topic" in off_topic.issues


# ---------------------------------------------------------------------------
# 7. Runtime：追问上下文 / Review 回填 / 超时 / 重新生成 / 质量提示
# ---------------------------------------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.events = []
        self.done = asyncio.Event()

    async def publish(self, event) -> None:
        self.events.append(event)
        if event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
            self.done.set()


class FakeProvider:
    def __init__(self, chunks: tuple[str, ...] = ("答案。",), delay: float = 0.0) -> None:
        self.chunks = chunks
        self.delay = delay
        self.contexts: list[tuple[object, AnswerContext]] = []

    async def stream(self, *, question, context):
        self.contexts.append((question, context))
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield chunk


async def test_runtime_inherits_followup_context() -> None:
    engine = QuestionEngine(generation=1)
    main, _ = engine.ingest_final(segment_id="s1", source="loopback", text="你项目为什么选择 Redis？")
    assert main is not None
    recorder = Recorder()
    provider = FakeProvider(chunks=("项目用 Redis 做缓存与会话存储。",))
    runtime = AnswerRuntime(provider=provider, publish=recorder.publish)
    request_id = await runtime.submit_question(main, session_id="sess_1")
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    assert runtime.status(request_id)["state"] == "completed"

    recorder.done.clear()
    follow, _detection = engine.ingest_final(segment_id="s2", source="loopback", text="那如果 Redis 宕机呢？")
    assert follow is not None and follow.parent_id == main.id
    await runtime.submit_question(follow, session_id="sess_1")
    await asyncio.wait_for(recorder.done.wait(), timeout=2)

    _question, context = provider.contexts[-1]
    assert context.parent_question == main.text
    assert context.previous_answer == "项目用 Redis 做缓存与会话存储。"
    assert context.follow_up_chain == (main.text,)
    assert main.text in context.recent_questions
    # 追问继承父问题的主题，而不是停在 follow_up
    assert context.question_topic == "project_experience"
    history = runtime.history("sess_1")
    assert [item["question"] for item in history] == [main.text, follow.text]
    assert history[-1]["chain"] == [main.text]
    await runtime.close()


async def test_runtime_review_refines_question_type_without_losing_text() -> None:
    engine = QuestionEngine(generation=1)
    question, detection = engine.ingest_final(
        segment_id="s", source="loopback", text="你怎么保证系统稳定？"
    )
    assert question is not None and detection is not None
    original_type = question.question_type

    async def review_call(text, det, recent):
        return {
            "decision": "confirmed",
            "confidence": 0.9,
            "question_type": "technical",
            "reason": "技术问题",
            "normalized_question": text,
        }

    recorder = Recorder()
    provider = FakeProvider(chunks=("可以从监控、限流、降级、重试几方面回答。",))
    runtime = AnswerRuntime(
        provider=provider,
        publish=recorder.publish,
        reviewer=ReviewService(call=review_call),
        review_mode="blocking",
    )
    await runtime.submit_question(question, session_id="sess_review")
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    reviewed_question, _context = provider.contexts[-1]
    assert reviewed_question.text == "你怎么保证系统稳定？"
    assert reviewed_question.question_type is QuestionType.TECHNICAL
    assert original_type is not QuestionType.TECHNICAL
    await runtime.close()


async def test_runtime_timeout_emits_failed_event() -> None:
    engine = QuestionEngine(generation=1)
    question, _ = engine.ingest_final(segment_id="s", source="loopback", text="什么是闭包？")
    assert question is not None
    recorder = Recorder()

    class SlowProvider:
        async def stream(self, *, question, context):
            yield "开头"
            await asyncio.sleep(1)

    runtime = AnswerRuntime(provider=SlowProvider(), publish=recorder.publish, timeout_seconds=0.05)
    request_id = await runtime.submit_question(question, session_id="sess_timeout")
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    status = runtime.status(request_id)
    assert status["state"] == "failed"
    assert status["error"] == "timeout"
    failed = recorder.events[-1]
    assert failed.type == "answer.failed"
    assert failed.payload == {
        "code": "timeout",
        "message": "answer generation timed out",
        "retryable": True,
        "risk": "failed",
    }
    await runtime.close()


async def test_runtime_regenerate_style_supersedes_old_answer() -> None:
    engine = QuestionEngine(generation=1)
    question, _ = engine.ingest_final(segment_id="s", source="loopback", text="请解释 Vue3 的响应式原理。")
    assert question is not None
    recorder = Recorder()
    provider = FakeProvider(chunks=("Vue3 ", "使用 Proxy。"), delay=0.03)
    runtime = AnswerRuntime(provider=provider, publish=recorder.publish)
    first = await runtime.submit_question(question, session_id="sess_regen")
    await asyncio.sleep(0.01)
    second = await runtime.regenerate(first, answer_style="concise")
    assert second is not None and second != first
    for _ in range(200):
        if runtime.status(second)["state"] == "completed":
            break
        await asyncio.sleep(0.01)
    assert runtime.status(first)["state"] == "cancelled"
    assert runtime.status(second)["state"] == "completed"
    assert provider.contexts[-1][1].answer_style_key == "concise"
    completed = [event for event in recorder.events if event.type == "answer.completed"]
    assert len(completed) == 1 and completed[0].request_id == second
    metrics = runtime.metrics()
    assert metrics["oldAnswerOverwrites"] == 0
    assert metrics["cancelSamples"] >= 1
    assert metrics["superseded"] >= 1
    assert metrics["firstTokenSamples"] >= 1
    await runtime.close()


async def test_runtime_quality_caveat_is_streamed_and_recorded() -> None:
    engine = QuestionEngine(generation=1)
    question, _ = engine.ingest_final(segment_id="s", source="loopback", text="你在项目里负责什么？")
    assert question is not None
    recorder = Recorder()
    provider = FakeProvider(chunks=("我负责优化接口，性能提升了 30%。",))
    runtime = AnswerRuntime(
        provider=provider,
        publish=recorder.publish,
        quality_checker=AnswerQualityChecker(),
    )
    request_id = await runtime.submit_question(question, session_id="sess_quality")
    await asyncio.wait_for(recorder.done.wait(), timeout=2)
    status = runtime.status(request_id)
    assert status["state"] == "completed"
    assert status["quality"]["ok"] is False
    assert "unsupported_personal_claim" in status["quality"]["issues"]
    completed = recorder.events[-1]
    assert completed.type == "answer.completed"
    assert "证据不足" in completed.payload["answer"]
    assert any(
        event.type == "answer.delta" and "证据不足" in str(event.payload.get("delta"))
        for event in recorder.events
    )
    # 流式增量拼起来与最终答案一致
    streamed = "".join(
        str(event.payload["delta"]) for event in recorder.events if event.type == "answer.delta"
    )
    assert streamed == completed.payload["answer"]
    assert runtime.metrics()["qualityIssues"]["unsupported_personal_claim"] == 1
    await runtime.close()


async def test_build_answer_stack_wires_profile_into_prompt(tmp_path: Path) -> None:
    import httpx

    connection, _resumes, _project, _resume = _seed_profile(tmp_path)
    streams: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload.get("stream"):
            streams.append(payload)
            body = 'data: {"choices":[{"delta":{"content":"我负责后端开发。"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, content=body.encode())
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "confirmed",
                                    "confidence": 0.95,
                                    "question_type": "project",
                                    "reason": "项目题",
                                    "normalized_question": "你在智能进销存系统里负责什么",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    recorder = Recorder()
    stack = build_answer_stack(
        store=KnowledgeStore(connection),
        publish=recorder.publish,
        api_key="test",
        transport=httpx.MockTransport(respond),
        profile_provider=lambda: build_profile(connection),
    )
    try:
        engine = QuestionEngine(generation=1)
        question, _ = engine.ingest_final(
            segment_id="s", source="loopback", text="你在智能进销存系统里负责什么？"
        )
        assert question is not None
        await stack.runtime.submit_question(question, session_id="sess_stack")
        await asyncio.wait_for(recorder.done.wait(), timeout=2)
        assert recorder.events[-1].type == "answer.completed"
        prompt = json.dumps(streams[0]["messages"], ensure_ascii=False)
        assert "智能进销存系统" in prompt
        assert "简历摘要" in prompt
    finally:
        await stack.close()
        close(connection)
