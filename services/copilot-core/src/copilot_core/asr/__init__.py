"""ASR 接入模块：协议约束、状态、VAD、Provider 与运行时。"""

from .aliyun import DashScopeParaformerProvider
from .coordinator import AsrCoordinator
from .deepgram import DeepgramProvider
from .glossary import Correction, Glossary, GlossaryEntry, GlossaryResult
from .manager import AsrManager
from .numbers import NumberChange, NumberResult, chinese_to_number, normalize_numbers
from .provider import (
    AsrAuthError,
    AsrError,
    AsrProvider,
    AsrProviderConfig,
    AsrRegistry,
    AsrResult,
    AsrUnavailable,
    MockAsrProvider,
)
from .state import AsrState, AsrStatusTracker
from .stream import AsrStreamError, AsrStreamTracker, AsrViolation
from .vad import EnergyVad, Segmenter, SpeechSegment, VadEvent, VadEventKind, VadFrame
from .vad_provider import EnergyVadProvider, VadProvider, VadUnavailable, WebRtcVadProvider

AsrRegistry.register("aliyun", DashScopeParaformerProvider)
AsrRegistry.register("deepgram", DeepgramProvider)

__all__ = [
    "AsrAuthError",
    "AsrCoordinator",
    "AsrError",
    "AsrManager",
    "AsrProvider",
    "AsrProviderConfig",
    "AsrRegistry",
    "AsrResult",
    "AsrState",
    "AsrStatusTracker",
    "AsrStreamError",
    "AsrStreamTracker",
    "AsrUnavailable",
    "AsrViolation",
    "Correction",
    "DashScopeParaformerProvider",
    "DeepgramProvider",
    "EnergyVad",
    "EnergyVadProvider",
    "Glossary",
    "GlossaryEntry",
    "GlossaryResult",
    "MockAsrProvider",
    "NumberChange",
    "NumberResult",
    "Segmenter",
    "SpeechSegment",
    "VadEvent",
    "VadEventKind",
    "VadFrame",
    "VadProvider",
    "VadUnavailable",
    "WebRtcVadProvider",
    "chinese_to_number",
    "normalize_numbers",
]
