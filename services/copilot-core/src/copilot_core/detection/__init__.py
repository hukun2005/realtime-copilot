"""P4 问题检测。"""

from .answer import (
    ANSWER_STYLES,
    DEFAULT_ANSWER_STYLE,
    EVIDENCE_LEVEL_RULES,
    AnswerContext,
    AnswerProvider,
    AnswerResult,
    AnswerStyle,
    UnavailableAnswerProvider,
    answer_question,
    build_answer_context,
    build_answer_messages,
    build_fast_answer_messages,
    resolve_style,
)
from .classifier import Detection, QuestionTopic, QuestionType, detect_language, detect_question
from .engine import QuestionEngine
from .followup import FollowUpResolver
from .llm import (
    DeepSeekAnswerProvider,
    DeepSeekClient,
    DeepSeekReviewer,
    LlmError,
    LlmNotConfigured,
    parse_review,
)
from .review import NoopReviewer, QuestionReviewer, ReviewDecision, apply_review
from .state import (
    InvalidTransition,
    Question,
    QuestionState,
    QuestionStore,
)
from .streaming import AnswerTaskManager, StreamingAnswerProvider
from .transcript import TranscriptEntry, TranscriptLog

__all__ = [
    "ANSWER_STYLES",
    "DEFAULT_ANSWER_STYLE",
    "EVIDENCE_LEVEL_RULES",
    "AnswerContext",
    "AnswerProvider",
    "AnswerResult",
    "AnswerStyle",
    "AnswerTaskManager",
    "DeepSeekAnswerProvider",
    "DeepSeekClient",
    "DeepSeekReviewer",
    "Detection",
    "FollowUpResolver",
    "InvalidTransition",
    "LlmError",
    "LlmNotConfigured",
    "NoopReviewer",
    "Question",
    "QuestionEngine",
    "QuestionReviewer",
    "QuestionState",
    "QuestionStore",
    "QuestionTopic",
    "QuestionType",
    "ReviewDecision",
    "StreamingAnswerProvider",
    "TranscriptEntry",
    "TranscriptLog",
    "UnavailableAnswerProvider",
    "answer_question",
    "apply_review",
    "build_answer_context",
    "build_answer_messages",
    "build_fast_answer_messages",
    "detect_language",
    "detect_question",
    "parse_review",
    "resolve_style",
]
