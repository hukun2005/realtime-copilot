"""采集控制面：状态机、sidecar 生命周期与音频来源管理。"""

from .controller import CaptureController, CaptureUnavailable
from .source_manager import (
    BROWSER_LEVEL_NOTE,
    POLICIES,
    POLICY_AUTO,
    POLICY_LOOPBACK_ONLY,
    POLICY_MANUAL_APP,
    POLICY_MANUAL_DEVICE,
    POLICY_PREFER_TENCENT,
    AudioSourceManager,
    CapturePlan,
    SourcePlanError,
)
from .state import ALLOWED_TRANSITIONS, CaptureState, CaptureStateMachine, InvalidTransition

__all__ = [
    "ALLOWED_TRANSITIONS",
    "BROWSER_LEVEL_NOTE",
    "POLICIES",
    "POLICY_AUTO",
    "POLICY_LOOPBACK_ONLY",
    "POLICY_MANUAL_APP",
    "POLICY_MANUAL_DEVICE",
    "POLICY_PREFER_TENCENT",
    "AudioSourceManager",
    "CaptureController",
    "CapturePlan",
    "CaptureState",
    "CaptureStateMachine",
    "CaptureUnavailable",
    "InvalidTransition",
    "SourcePlanError",
]
