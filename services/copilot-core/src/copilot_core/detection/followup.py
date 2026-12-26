"""P4.3 / V2：追问与主问题的上下文关联（支持追问链）。

每个来源（loopback/mic）维护一条有界的追问链：
- 新主问题重置链：root == last == 新问题 id；
- 追问（有上下文）挂到链尾：parent = last，last 更新为追问 id，root 不变；
- 超过 ``timeout_seconds`` 未活动视为上下文过期。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .classifier import Detection, QuestionType

MAX_CHAIN = 8


@dataclass
class _Chain:
    root_id: str
    last_id: str
    updated: float
    ids: list[str]


class FollowUpResolver:
    """保存每来源最近的追问链，关联显式追问。"""

    def __init__(self, *, timeout_seconds: float = 120.0, max_chain: int = MAX_CHAIN) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_chain = max(1, max_chain)
        self._chains: dict[str, _Chain] = {}

    def has_context(self, source: str, *, now: float | None = None) -> bool:
        return self._get(source, now=now) is not None

    def resolve(
        self,
        detection: Detection,
        *,
        now: float | None = None,
    ) -> tuple[str | None, str]:
        if detection.question_type is not QuestionType.FOLLOW_UP:
            return None, "not a follow-up"
        chain = self._get(detection.source, now=now)
        if chain is None:
            return None, "no active main question or context expired"
        return chain.last_id, f"linked to {chain.last_id} within {self.timeout_seconds:.0f}s"

    def chain(self, source: str, *, now: float | None = None) -> tuple[str, ...]:
        """返回当前追问链（root → last）；过期或无上下文返回空元组。"""
        chain = self._get(source, now=now)
        return tuple(chain.ids) if chain is not None else ()

    def register(
        self,
        *,
        source: str,
        question_id: str,
        question_type: QuestionType,
        now: float | None = None,
        has_parent: bool = False,
    ) -> None:
        timestamp = now if now is not None else time.monotonic()
        current = self._get(source, now=timestamp)
        if question_type is QuestionType.FOLLOW_UP and has_parent and current is not None:
            ids = [*current.ids, question_id][-self.max_chain :]
            self._chains[source] = _Chain(
                root_id=current.root_id,
                last_id=question_id,
                updated=timestamp,
                ids=ids,
            )
            return
        self._chains[source] = _Chain(
            root_id=question_id,
            last_id=question_id,
            updated=timestamp,
            ids=[question_id],
        )

    def clear(self, source: str | None = None) -> None:
        if source is None:
            self._chains.clear()
        else:
            self._chains.pop(source, None)

    def _get(self, source: str, *, now: float | None = None) -> _Chain | None:
        item = self._chains.get(source)
        if item is None:
            return None
        timestamp = now if now is not None else time.monotonic()
        if timestamp - item.updated > self.timeout_seconds:
            self._chains.pop(source, None)
            return None
        return item
