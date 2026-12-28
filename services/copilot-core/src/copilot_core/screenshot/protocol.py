"""把内部 ScreenshotEvent 适配为协议 v1 事件（JSON Schema 为唯一事实源）。"""

from __future__ import annotations

from typing import Any

from copilot_protocol import make_event

from .runtime import ScreenshotEvent


def to_protocol_event(event: ScreenshotEvent) -> Any:
    """构造并校验协议事件；payload 字段不合法时抛出 ProtocolViolation。"""
    return make_event(event.type, event.payload, request_id=event.request_id)
