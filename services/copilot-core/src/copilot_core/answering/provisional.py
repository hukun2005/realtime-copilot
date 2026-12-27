"""V2.1.1：基于稳定 ASR Partial 的临时草稿回答控制器。

低风险提前响应：

- 只在功能开关启用、来源为面试官（loopback）、文本达到最小长度、
  连续多次 Partial 稳定、具备明确提问特征、规则分类置信度达标时创建临时回答；
- 临时回答必须标记为草稿（``answer.started.draft=true``），Final 到达后确认或替换；
- 复用 AnswerRuntime 的 generation / cancel 机制，新问题立即抢占旧问题；
- 无法稳定识别时宁可不创建，等待 Final 正常流程。
"""

from __future__ import annotations

import difflib
import re
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..detection import Question, QuestionEngine, QuestionType, detect_question
from .answer_runtime import AnswerRuntime

_QUESTION_HINT = re.compile(
    r"(什么|怎么|如何|为什么|哪些|是否|吗|呢|？|\?|解释|介绍|说说|谈谈|区别|原理|"
    r"你(在|的|负责|做|主导|实现|设计|开发|搭建|怎么|如何|为什么))"
)
_QUESTION_MARK = re.compile(r"(吗|呢|什么|怎么|如何|为什么|哪些|是否|？|\?)")
_STATEMENT_END = re.compile(r"[。.]\s*$")


@dataclass
class ProvisionalConfig:
    enabled: bool = False
    min_chars: int = 8
    stable_partials: int = 2
    min_confidence: float = 0.6
    reuse_similarity: float = 0.75
    max_segments: int = 16


@dataclass(frozen=True)
class FinalDecision:
    action: str  # reuse | cancel | regenerate | none
    request_id: str | None = None


def _normalize(text: str) -> str:
    return re.sub(r"[\s，。！？、；：,.!?;:]+", "", (text or "").strip().lower())


def _similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    return difflib.SequenceMatcher(None, left, right).ratio()


class ProvisionalAnswerController:
    """监听 Partial/Final，决定是否创建、复用、取消临时回答。"""

    def __init__(
        self,
        *,
        runtime: AnswerRuntime,
        engine: QuestionEngine,
        config: ProvisionalConfig | None = None,
        sources: set[str] | None = None,
        session_id: Any = None,
    ) -> None:
        self._runtime = runtime
        self._engine = engine
        self.config = config or ProvisionalConfig()
        self._sources = sources or {"loopback"}
        self._session_id = session_id
        self._states: dict[tuple[str, str], dict[str, Any]] = {}
        self._order: deque[tuple[str, str]] = deque()
        self.created = 0
        self.reused = 0
        self.cancelled_on_final = 0
        self.replaced = 0
        self.rejected = 0

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def _session(self, override: str | None = None) -> str:
        if override:
            return override
        raw = self._session_id() if callable(self._session_id) else self._session_id
        return raw or "sess_standalone"

    async def on_partial(
        self,
        *,
        segment_id: str,
        source: str,
        text: str,
        session_id: str | None = None,
    ) -> str | None:
        """处理一条 ASR Partial；满足全部条件时创建临时回答并返回 request_id。"""
        if not self.config.enabled or not segment_id:
            return None
        # 临时回答只用于面试官声音（默认 loopback），明确排除用户自己的麦克风。
        if source == "mic":
            return None
        if "all" not in self._sources and source not in self._sources:
            return None
        cleaned = (text or "").strip()
        if len(_normalize(cleaned)) < self.config.min_chars:
            return None
        key = (source, segment_id)
        state = self._states.get(key)
        if state is None:
            state = {"text": "", "stable": 0, "request_id": None, "question": None}
            self._states[key] = state
            self._order.append(key)
            while len(self._order) > max(1, self.config.max_segments):
                stale_key = self._order.popleft()
                self._states.pop(stale_key, None)
        existing = state.get("request_id")
        if existing is not None:
            if self._runtime.is_running(existing):
                # 同一 segment 已创建临时回答：不重复发起模型请求。
                return None
            state["request_id"] = None
        normalized = _normalize(cleaned)
        similarity = _similarity(normalized, state["text"])
        if state["text"] and similarity >= 0.92:
            state["stable"] = int(state["stable"]) + 1
        else:
            state["stable"] = 1
        state["text"] = normalized
        if int(state["stable"]) < max(1, self.config.stable_partials):
            return None
        if not _QUESTION_HINT.search(cleaned):
            self.rejected += 1
            return None
        if _STATEMENT_END.search(cleaned) and not _QUESTION_MARK.search(cleaned):
            # 明显陈述句不提前回答。
            self.rejected += 1
            return None
        detection = detect_question(
            text=cleaned,
            source=source,
            segment_id=segment_id,
            has_context=self._engine.resolver.has_context(source),
        )
        if not detection.is_question or detection.question_type is QuestionType.STATEMENT:
            self.rejected += 1
            return None
        if detection.confidence < self.config.min_confidence:
            self.rejected += 1
            return None
        question = Question(
            text=cleaned,
            normalized_text=detection.normalized_text,
            question_type=detection.question_type,
            confidence=detection.confidence,
            source=source,
            segment_id=segment_id,
            topic=detection.topic.value,
            topic_confidence=detection.topic_confidence,
            language=detection.language,
        )
        request_id = await self._runtime.submit_question(
            question,
            session_id=self._session(session_id),
            provisional=True,
        )
        state["request_id"] = request_id
        state["question"] = question
        self.created += 1
        return request_id

    async def on_final(
        self,
        *,
        segment_id: str,
        source: str,
        text: str,
        question: Question | None,
        session_id: str | None = None,
    ) -> FinalDecision:
        """Final 到达：基本一致复用；实质差异取消旧任务；不再是问题则取消。"""
        key = (source, segment_id)
        state = self._states.pop(key, None)
        if state is None:
            return FinalDecision("none")
        request_id = state.get("request_id")
        if not request_id:
            return FinalDecision("none")
        if not self._runtime.is_running(request_id):
            status = self._runtime.status(request_id)
            current_state = str(status.get("state") or "") if status is not None else ""
            provisional_text = str(state.get("text") or "")
            if (
                current_state == "completed"
                and question is not None
                and _similarity(_normalize(question.text or text), provisional_text)
                >= self.config.reuse_similarity
            ):
                # 草稿在 Final 到达前已经生成完毕且内容基本一致：直接复用，不再重复请求模型。
                self.reused += 1
                return FinalDecision("reuse", request_id)
            # 已取消/失败/被抢占/内容差异：交给正常 Final 流程处理。
            return FinalDecision("none")
        if question is None:
            await self._runtime.cancel(request_id, reason="review_rejected")
            self.cancelled_on_final += 1
            return FinalDecision("cancel", request_id)
        provisional_text = str(state.get("text") or "")
        final_normalized = _normalize(question.text or text)
        if _similarity(final_normalized, provisional_text) >= self.config.reuse_similarity:
            confirmed = await self._runtime.confirm_provisional(request_id, question)
            if confirmed:
                self.reused += 1
                return FinalDecision("reuse", request_id)
        await self._runtime.cancel(request_id, reason="superseded")
        self.replaced += 1
        return FinalDecision("regenerate", request_id)

    async def reset(self) -> int:
        """采集停止/会话结束时取消仍存活的临时回答并清空状态。"""
        cancelled = 0
        for state in list(self._states.values()):
            request_id = state.get("request_id")
            if request_id and self._runtime.is_running(request_id):
                cancelled += int(await self._runtime.cancel(request_id, reason="session_stopped"))
        self._states.clear()
        self._order.clear()
        return cancelled

    def metrics(self) -> dict[str, Any]:
        total = self.created
        return {
            "enabled": self.enabled,
            "created": self.created,
            "reused": self.reused,
            "cancelledOnFinal": self.cancelled_on_final,
            "replaced": self.replaced,
            "rejected": self.rejected,
            "activeStates": len(self._states),
            "reuseRate": round(self.reused / total, 3) if total else 0.0,
            "cancelRate": round(self.cancelled_on_final / total, 3) if total else 0.0,
            "replaceRate": round(self.replaced / total, 3) if total else 0.0,
        }
