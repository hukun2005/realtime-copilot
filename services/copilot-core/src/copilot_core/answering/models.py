"""P51-01：实时问答任务模型。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum

from ..detection import Question


class TaskState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


TERMINAL = {TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED}


@dataclass
class AnswerTask:
    request_id: str
    session_id: str
    question: Question
    generation: int
    state: TaskState = TaskState.QUEUED
    sequence: int = 0
    text: str = ""
    created_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    answer_style: str | None = None
    parent_request_id: str | None = None
    quality: dict[str, object] | None = None
    first_token_ms: float | None = None
    # V2.1：流式风险状态（safe / reviewing / unsupported / failed）与原因。
    risk: str = "reviewing"
    risk_reasons: tuple[str, ...] = ()
    # V2.1.1：基于 ASR Partial 提前创建的草稿回答（需在 Final 到达时确认或替换）。
    provisional: bool = False
    # V2.1.1：后台 Review 在已有输出后拒绝，最终风险不得标记为 safe。
    review_rejected: bool = False
    # V2.1.2：失败是否可重试（供 Provisional 控制器做受控重试判断）。
    error_retryable: bool = False
    # V2.1.2：已完成草稿被 Final 否定后撤销。
    revoked: bool = False

    def next_sequence(self) -> int:
        self.sequence += 1
        return self.sequence

    def finish(self, state: TaskState) -> None:
        if state not in TERMINAL:
            raise ValueError(f"not terminal: {state}")
        self.state = state
        self.finished_at = time.monotonic()
