"""P51-05 / V2：SSE Answer 运行时装配。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ..detection.llm import DeepSeekAnswerProvider, DeepSeekClient
from ..knowledge import KnowledgeStore, PersonalProfile
from .answer_runtime import AnswerRuntime
from .events import RuntimeEvent
from .quality import AnswerQualityChecker
from .rag import RagContextBuilder
from .review import ReviewService, deepseek_review_call


@dataclass
class AnswerStack:
    runtime: AnswerRuntime
    client: DeepSeekClient

    async def close(self) -> None:
        await self.runtime.close()
        await self.client.close()


def build_answer_stack(
    *,
    store: KnowledgeStore,
    publish,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    transport=None,
    enable_review: bool = True,
    enable_quality: bool = True,
    profile_provider: Callable[[], PersonalProfile | None] | None = None,
    answer_style: str = "natural",
    answer_timeout_seconds: float = 60.0,
) -> AnswerStack:
    """复用 DeepSeekClient/Provider/Reviewer、RAG、个人资料与质量检查，不复制实现。"""
    client = DeepSeekClient(
        api_key=api_key,
        base_url=base_url,
        model=model,
        transport=transport,
    )
    reviewer = ReviewService(call=deepseek_review_call(client.complete)) if enable_review else None
    runtime = AnswerRuntime(
        provider=DeepSeekAnswerProvider(client),
        publish=publish,
        context_factory=RagContextBuilder(
            store,
            profile_provider=profile_provider,
            default_style=answer_style,
        ).build,
        reviewer=reviewer,
        quality_checker=AnswerQualityChecker() if enable_quality else None,
        timeout_seconds=answer_timeout_seconds,
    )
    return AnswerStack(runtime=runtime, client=client)


async def collect_events(events: list[RuntimeEvent]):
    async def publish(event: RuntimeEvent) -> None:
        events.append(event)

    return publish
