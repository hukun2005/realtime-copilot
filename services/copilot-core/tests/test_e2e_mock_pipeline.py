"""V2 阶段九：端到端集成（Mock 服务）。

链路：ASR final 事件 → 转写落库 → 问题识别 → Review → 个人资料/RAG → LLM 流式 → 协议事件 → 订阅端收到终态。
真实 ASR / 真实 DeepSeek 的验收属于 BLOCKED（无 Key 与真实设备），见 docs/ACCEPTANCE_V2.md。
"""

from __future__ import annotations

import asyncio
import json

import httpx
from copilot_core.answering import build_answer_stack, to_protocol
from copilot_core.app import create_app
from copilot_core.knowledge import KnowledgeChunk, KnowledgeStore, build_profile
from copilot_core.resume import ResumeProject, ResumeStore

from copilot_protocol import make_event

ANSWER_TEXT = "我在智能进销存系统中负责后端 Python 开发。"
REVIEW_JSON = {
    "decision": "confirmed",
    "confidence": 0.92,
    "question_type": "project",
    "reason": "项目经历问题",
    "normalized_question": "你在智能进销存系统里负责什么？",
}


def _deepseek_transport(captured: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(body)
        if body.get("stream"):
            lines = []
            for piece in ("我在", "智能进销存系统", "中负责后端 Python 开发。"):
                chunk = {"choices": [{"delta": {"content": piece}}]}
                lines.append(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n")
            lines.append("data: [DONE]\n\n")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join(lines).encode("utf-8"),
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(REVIEW_JSON, ensure_ascii=False)}}]},
        )

    return httpx.MockTransport(handler)


def _seed_personal_data(db) -> None:
    resumes = ResumeStore(db)
    resume = resumes.create(
        name="张三",
        file_name="cv.pdf",
        file_hash="h_e2e",
        raw_text="张三\n本科 计算机科学\n技能：Python、Vue3\n项目经历\n智能进销存系统\n- 使用 Python 和 Vue3 开发",
    )
    project = ResumeProject(
        id="rp_e2e",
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
    KnowledgeStore(db).add(
        KnowledgeChunk(
            chunk_id="kc_e2e",
            project_id=project.id,
            repository_id="repo_e2e",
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


async def test_asr_final_to_answer_events_end_to_end(config, token, data_dir, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("RTC_ASR_PROVIDER", raising=False)
    monkeypatch.delenv("RTC_QUESTION_SOURCES", raising=False)
    app = create_app(config, token=token, data_dir=data_dir, version="test")

    async with app.router.lifespan_context(app):
        db = app.state.db
        _seed_personal_data(db)
        captured: list[dict] = []
        events = []
        done = asyncio.Event()

        async def publish(event) -> None:
            events.append(event)
            await app.state.answer_publisher.publish(event)
            if event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
                done.set()

        stack = build_answer_stack(
            store=KnowledgeStore(db),
            publish=publish,
            api_key="test-key",
            transport=_deepseek_transport(captured),
            profile_provider=lambda: build_profile(db),
        )
        app.state.answer_runtime = stack.runtime
        app.state.answer_stack = stack
        session_id = "sess_e2e_0001"
        await app.state.transcript_handler.start(session_id, generation=1)
        subscription = app.state.answer_publisher.subscribe(session_id)

        asr_final = make_event(
            "asr.final",
            {
                "segmentId": "seg_e2e",
                "source": "loopback",
                "startTsNs": 0,
                "endTsNs": 1,
                "revision": 1,
                "text": "你在智能进销存系统里负责什么？",
            },
        )
        await app.state.asr_events(asr_final)
        await app.state.transcript_handler.flush()
        await asyncio.wait_for(done.wait(), timeout=5)
        await stack.close()

        # 1. 事件序列完整且全部符合协议
        types = [event.type for event in events]
        assert types[0] == "answer.started"
        assert "answer.delta" in types
        assert types[-1] == "answer.completed"
        for event in events:
            model = to_protocol(event)
            assert model.type == event.type

        started = to_protocol(events[0])
        assert started.payload.question == "你在智能进销存系统里负责什么？"
        assert started.payload.question_type.root == "project"
        completed = to_protocol(events[-1])
        assert completed.payload.answer == ANSWER_TEXT

        # 2. 订阅端收到同一请求的终态事件
        received = []
        while True:
            item = await asyncio.wait_for(subscription.get(), timeout=1)
            assert item is not None
            received.append(item.type)
            if item.type in ("answer.completed", "answer.cancelled", "answer.failed"):
                break
        assert received[-1] == "answer.completed"
        assert "answer.started" in received

        # 3. Prompt 注入个人资料与代码证据（真实性约束 + 来源标记）
        stream_bodies = [body for body in captured if body.get("stream")]
        assert len(stream_bodies) == 1
        prompt_text = json.dumps(stream_bodies[0]["messages"], ensure_ascii=False)
        assert "智能进销存系统" in prompt_text
        assert "[简历]" in prompt_text
        assert "create_order" in prompt_text or "订单创建与库存扣减" in prompt_text
        # V2.1.1：高置信度规则问题不再同步调用 LLM Review，避免首段回答前多一次模型往返。
        review_bodies = [body for body in captured if not body.get("stream")]
        assert review_bodies == []
        assert stack.runtime.metrics()["reviewSkipped"] == 1
        assert stack.runtime.metrics()["reviewDeferred"] == 0

        # 4. 转写落库、问题识别与历史记录
        row = db.execute(
            "SELECT text, source FROM transcript_segments WHERE segment_id = ?", ("seg_e2e",)
        ).fetchone()
        assert row is not None and row["text"] == "你在智能进销存系统里负责什么？"
        assert app.state.detection.metrics()["questions"] == 1
        history = stack.runtime.history(session_id)
        assert len(history) == 1
        assert history[0]["state"] == "completed"
        assert history[0]["answer"] == ANSWER_TEXT
        assert stack.runtime.metrics()["oldAnswerOverwrites"] == 0
        app.state.answer_publisher.unsubscribe(subscription)
