"""P52-04：RuntimeEvent 协议映射。"""

from __future__ import annotations

from copilot_core.answering import to_protocol
from copilot_core.answering.events import RuntimeEvent


def event(kind: str, payload: dict) -> RuntimeEvent:
    return RuntimeEvent(
        type=kind,
        session_id="sess_01JAY0000000000000000001",
        request_id="req_01JAY0000000000000000001",
        question_id="q_01JAY0000000000000000001",
        generation=1,
        sequence=1,
        payload=payload,
    )


def test_maps_all_answer_events() -> None:
    cases = [
        ("answer.started", {"question": "闭包", "questionType": "technical", "status": "running"}),
        ("answer.delta", {"delta": "x"}),
        ("answer.completed", {"answer": "x", "finishReason": "stop", "usage": None}),
        ("answer.cancelled", {"reason": "user_cancelled"}),
        ("answer.failed", {"code": "x", "message": "x", "retryable": False}),
    ]
    for kind, payload in cases:
        model = to_protocol(event(kind, payload))
        assert model.type == kind
        assert model.sequence == 1
        assert model.session_id.root.startswith("sess_")


def test_runtime_emitted_payloads_conform_to_schema() -> None:
    """AnswerRuntime 真实产出的 payload 必须全部能映射为协议事件（含 review_rejected）。"""
    import asyncio

    from copilot_core.answering import AnswerRuntime
    from copilot_core.answering.review import ReviewService
    from copilot_core.detection import QuestionEngine

    engine = QuestionEngine(generation=1)
    item, _ = engine.ingest_final(segment_id="seg_conform", source="loopback", text="什么是闭包？")
    assert item is not None

    async def run(provider, reviewer=None):
        events = []
        done = asyncio.Event()

        async def publish(runtime_event):
            events.append(runtime_event)
            if runtime_event.type in ("answer.completed", "answer.cancelled", "answer.failed"):
                done.set()

        runtime = AnswerRuntime(
            provider=provider,
            publish=publish,
            reviewer=reviewer,
            review_mode="blocking" if reviewer is not None else "background",
        )
        request_id = await runtime.submit_question(item, session_id="sess_01JAY0000000000000000001")
        await asyncio.wait_for(done.wait(), timeout=2)
        for runtime_event in events:
            model = to_protocol(runtime_event)
            assert model.type == runtime_event.type
        return runtime.status(request_id), events

    class Provider:
        async def stream(self, *, question, context):
            yield "答案"

    status, events = asyncio.run(run(Provider()))
    assert status["state"] == "completed"
    assert events[0].payload["questionType"] == "technical"
    assert events[-1].payload["usage"] is None

    async def reject(text, detection, recent):
        return {
            "decision": "rejected",
            "confidence": 0.9,
            "question_type": "statement",
            "reason": "no",
            "normalized_question": text,
        }

    status, events = asyncio.run(run(Provider(), reviewer=ReviewService(call=reject)))
    assert status["state"] == "cancelled"
    assert events[-1].payload["reason"] == "review_rejected"
