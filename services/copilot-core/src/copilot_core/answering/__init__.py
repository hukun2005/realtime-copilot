"""P5 / V2 实时问答运行时（answering，避免与 copilot_core.runtime 启动模块冲突）。"""

from .answer_runtime import AnswerRuntime, EventPublisher, StreamProvider
from .events import RuntimeEvent
from .factory import AnswerStack, build_answer_stack
from .ingest import FinalGuard, is_meaningful
from .models import AnswerTask, TaskState
from .protocol import to_protocol
from .provisional import FinalDecision, ProvisionalAnswerController, ProvisionalConfig
from .publisher import AnswerEventPublisher, Subscription
from .quality import AnswerQualityChecker, LlmQualityReviewer, QualityReport, caveat_for
from .rag import RagContextBuilder
from .review import ReviewOutcome, ReviewService, ReviewStatus, deepseek_review_call
from .truthfulness import (
    LEVEL_RULES,
    RISK_FAILED,
    RISK_REVIEWING,
    RISK_SAFE,
    RISK_UNSUPPORTED,
    EvidenceGate,
    EvidenceLevel,
    RiskAssessment,
    assess_answer,
    combine_risk,
    evaluate_gate,
    extract_personal_claims,
    is_personal_question,
)

__all__ = [
    "LEVEL_RULES",
    "RISK_FAILED",
    "RISK_REVIEWING",
    "RISK_SAFE",
    "RISK_UNSUPPORTED",
    "AnswerEventPublisher",
    "AnswerQualityChecker",
    "AnswerRuntime",
    "AnswerStack",
    "AnswerTask",
    "EventPublisher",
    "EvidenceGate",
    "EvidenceLevel",
    "FinalDecision",
    "FinalGuard",
    "LlmQualityReviewer",
    "ProvisionalAnswerController",
    "ProvisionalConfig",
    "QualityReport",
    "RagContextBuilder",
    "ReviewOutcome",
    "ReviewService",
    "ReviewStatus",
    "RiskAssessment",
    "RuntimeEvent",
    "StreamProvider",
    "Subscription",
    "TaskState",
    "assess_answer",
    "build_answer_stack",
    "caveat_for",
    "combine_risk",
    "deepseek_review_call",
    "evaluate_gate",
    "extract_personal_claims",
    "is_meaningful",
    "is_personal_question",
    "to_protocol",
]
