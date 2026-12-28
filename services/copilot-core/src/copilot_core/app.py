"""FastAPI 应用装配：``/healthz``、``/ws/v1/events`` 与采集控制面。

应用本身不负责绑定端口（见 :mod:`copilot_core.runtime`），以便测试直接注入
配置与临时数据目录。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Header, HTTPException, UploadFile, WebSocket
from fastapi.responses import JSONResponse

from copilot_protocol import PROTOCOL_VERSION, event_to_wire, make_asr_status
from copilot_protocol.models import CaptureStartPayload, LoopbackOptions, MicOptions

from .answering import (
    AnswerEventPublisher,
    FinalGuard,
    ProvisionalAnswerController,
    ProvisionalConfig,
    build_answer_stack,
)
from .asr import AsrCoordinator, AsrProviderConfig, AsrRegistry, AsrStatusTracker
from .audio import AudioHub
from .audio.discovery import AudioDiscoveryService
from .capture import AudioSourceManager, CaptureController, CaptureState, SourcePlanError
from .config import AppConfig
from .detection import QuestionEngine
from .evaluation import EndToEndLatencyTracker
from .github import (
    GitHubClient,
    GitHubError,
    GitHubStore,
    analyze_github_repository,
    parse_target,
    project_exists,
)
from .knowledge import KnowledgeStore, build_profile
from .logging_setup import get_logger
from .memory import process_memory
from .rag import build_rag_context
from .resume import ResumeFileError, ResumeProjectUpdate, ResumeStore, ingest_resume, sanitize_filename
from .screenshot import (
    MAX_IMAGE_BYTES,
    MAX_IMAGES,
    MAX_TOTAL_BYTES,
    ImageValidationError,
    ProblemRecognizer,
    ProgrammingAnswerEngine,
    ScreenshotEvent,
    ScreenshotImage,
    ScreenshotLatencyTracker,
    ScreenshotRuntime,
    ScreenshotRuntimeError,
    build_screenshot_recognizer,
    describe_screenshot_ai,
    language_preference_from_env,
    to_protocol_event,
    validate_screenshot_images,
)
from .security import build_runtime_info, remove_runtime_file, write_runtime_file
from .storage import close, open_database
from .tickets import TicketIssuer
from .transcript import (
    TranscriptAssembler,
    TranscriptBuffer,
    TranscriptHandler,
    TranscriptStore,
)
from .ws.connection import EventConnection

logger = get_logger("copilot_core.app")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _screenshot_http_error(exc: ScreenshotRuntimeError) -> HTTPException:
    status_map = {
        "screenshot_busy": 429,
        "invalid_request_id": 400,
        "invalid_mode": 400,
        "invalid_timestamp": 400,
        "unknown_style": 400,
        "question_required": 400,
        "no_images": 400,
        "invalid_image_data": 400,
        "unsupported_image_type": 400,
        "empty_image": 400,
        "image_too_large": 413,
        "total_size_exceeded": 413,
        "too_many_images": 413,
        "screenshot_not_found": 404,
        "screenshot_not_ready": 409,
        "screenshot_not_completed": 409,
        "answer_runtime_unavailable": 503,
        "runtime_closed": 503,
    }
    status = status_map.get(exc.code, 500)
    return HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})


def _parse_screenshot_timestamp(value: Any) -> int | None:
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ScreenshotRuntimeError("invalid_timestamp", "时间戳无效") from exc
    if number < 0:
        raise ScreenshotRuntimeError("invalid_timestamp", "时间戳无效")
    return number


def _parse_screenshot_images(raw_images: Any) -> list[ScreenshotImage]:
    if not isinstance(raw_images, list) or not raw_images:
        raise ScreenshotRuntimeError("no_images", "没有可识别的截图")
    if len(raw_images) > MAX_IMAGES:
        raise ScreenshotRuntimeError("too_many_images", f"最多支持 {MAX_IMAGES} 张截图")
    images: list[ScreenshotImage] = []
    for index, item in enumerate(raw_images):
        if isinstance(item, str):
            data_url: Any = item
            image_id = f"img_{index}"
            width: int | None = None
            height: int | None = None
        elif isinstance(item, dict):
            data_url = item.get("dataUrl") or item.get("data_url")
            image_id = str(item.get("imageId") or item.get("id") or f"img_{index}")[:64]
            raw_width = item.get("width")
            raw_height = item.get("height")
            width = raw_width if isinstance(raw_width, int) and raw_width > 0 else None
            height = raw_height if isinstance(raw_height, int) and raw_height > 0 else None
        else:
            raise ScreenshotRuntimeError("invalid_image_data", "图片数据格式无效")
        if not isinstance(data_url, str):
            raise ScreenshotRuntimeError("invalid_image_data", "图片数据格式无效")
        try:
            images.append(
                ScreenshotImage.from_data_url(data_url, image_id=image_id, width=width, height=height)
            )
        except ImageValidationError as exc:
            raise ScreenshotRuntimeError(exc.code, exc.message) from exc
    try:
        validate_screenshot_images(images)
    except ImageValidationError as exc:
        raise ScreenshotRuntimeError(exc.code, exc.message) from exc
    return images


def create_app(
    config: AppConfig,
    *,
    token: str,
    data_dir: Path,
    version: str,
    runtime_path: Path | None = None,
) -> FastAPI:
    """构造 FastAPI 应用。

    Args:
        config: 已校验配置。
        token: 本次运行的鉴权令牌。
        data_dir: 数据目录（SQLite 与 ``runtime.json`` 的默认位置）。
        version: 服务版本。
        runtime_path: 若非 ``None``，启动时写入、退出时删除该运行时文件。

    Returns:
        配置好的应用；``/docs`` 等自动文档已关闭，减少暴露面。
    """
    ui_connections: set[EventConnection] = set()
    latency = EndToEndLatencyTracker(
        environment=os.environ.get("RTC_LATENCY_ENV", "unspecified")
    )
    screenshot_latency = ScreenshotLatencyTracker(
        environment=os.environ.get("RTC_LATENCY_ENV", "unspecified")
    )

    async def broadcast(event: Any) -> None:
        """把状态事件广播给所有 UI/bridge 连接（尽力而为）。"""
        for connection in list(ui_connections):
            try:
                await connection.send_event(event)
            except Exception:
                ui_connections.discard(connection)

    async def asr_events(event: Any) -> None:
        """广播 ASR 事件，再依次交给转写与问题检测。"""
        await broadcast(event)
        handler = getattr(app.state, "transcript_handler", None)
        if handler is not None:
            try:
                await handler.handle(event)
            except Exception:
                logger.exception("transcript handler failed")
        event_type = getattr(event, "type", None)
        if event_type not in ("asr.partial", "asr.final"):
            return
        try:
            wire = event_to_wire(event)
            payload = wire["payload"]
            # 默认只用 loopback（面试官）触发问题检测/草稿回答，避免用户本人麦克风语音误触发回答。
            sources = getattr(app.state, "question_sources", {"loopback"})
            if "all" not in sources and payload["source"] not in sources:
                return
            session_id = getattr(handler, "session_id", None) or "sess_standalone"
            provisional = getattr(app.state, "provisional_controller", None)
            if event_type == "asr.partial":
                # V2.1.1：Partial 只用于创建明确标记为草稿的临时回答，不作为最终答案依据。
                if provisional is not None and provisional.enabled:
                    request_id = await provisional.on_partial(
                        segment_id=payload["segmentId"],
                        source=payload["source"],
                        text=payload["text"],
                        session_id=session_id,
                    )
                    runtime = getattr(app.state, "answer_runtime", None)
                    if request_id and runtime is not None:
                        status = runtime.status(request_id)
                        if status is not None:
                            latency.mark_detection(payload["segmentId"], str(status["questionId"]))
                return
            latency.mark_asr_final(payload["segmentId"])
            question, _detection = app.state.detection.ingest_final(
                segment_id=payload["segmentId"],
                source=payload["source"],
                text=payload["text"],
            )
            if question is not None:
                latency.mark_detection(payload["segmentId"], question.id)
            runtime = getattr(app.state, "answer_runtime", None)
            if provisional is not None and provisional.enabled:
                decision = await provisional.on_final(
                    segment_id=payload["segmentId"],
                    source=payload["source"],
                    text=payload["text"],
                    question=question,
                    session_id=session_id,
                )
                if decision.action in ("reuse", "cancel"):
                    return
            if question is None or runtime is None:
                return
            if not app.state.final_guard.accept(
                event_id=str(wire.get("eventId") or ""),
                session_id=session_id,
                source=payload["source"],
                segment_id=payload["segmentId"],
                text=payload["text"],
            ):
                return
            await runtime.submit_question(question, session_id=session_id)
        except Exception:
            logger.exception("question runtime failed")

    tickets = TicketIssuer(ttl_seconds=config.capture.ticket_ttl_seconds)
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.audio.pipeline.start()
        database = open_database(config.database_path(data_dir))
        app.state.db = database
        app.state.transcript_handler = TranscriptHandler(
            assembler=TranscriptAssembler(),
            buffer=TranscriptBuffer(),
            store=TranscriptStore(database),
            broadcast=broadcast,
            logger=get_logger("copilot_core.transcript"),
        )
        answer_stack = None
        if os.environ.get("DEEPSEEK_API_KEY"):
            try:
                answer_stack = build_answer_stack(
                    store=KnowledgeStore(database),
                    publish=app.state.answer_publisher.publish,
                    profile_provider=lambda: build_profile(database),
                    answer_timeout_seconds=float(
                        os.environ.get("RTC_ANSWER_TIMEOUT_SECONDS", "60")
                    ),
                    latency=latency,
                )
                app.state.answer_runtime = answer_stack.runtime
                app.state.answer_stack = answer_stack
            except Exception:
                logger.exception("answer runtime creation failed")
        # V2.2：独立截图运行时（不触碰语音 AnswerRuntime 的 session/provisional/history）。
        try:
            screenshot_recognizer = build_screenshot_recognizer()
        except Exception:
            logger.exception("screenshot recognizer creation failed")
            screenshot_recognizer = ProblemRecognizer(ocr=None, vision=None, vision_enabled=False)
        answer_stack_ready = getattr(app.state, "answer_stack", None)
        screenshot_engine = None
        if answer_stack_ready is not None:
            try:
                screenshot_engine = ProgrammingAnswerEngine(
                    client=answer_stack_ready.client,
                    language_preference=language_preference_from_env(),
                    detail_style=os.environ.get("RTC_SCREENSHOT_STYLE", "detailed"),
                )
            except Exception:
                logger.exception("screenshot answer engine creation failed")

        async def publish_screenshot_event(event: ScreenshotEvent) -> None:
            await broadcast(to_protocol_event(event))

        screenshot_runtime = ScreenshotRuntime(
            recognizer=screenshot_recognizer,
            answer_engine=screenshot_engine,
            publish=publish_screenshot_event,
            latency=screenshot_latency,
            max_concurrent=_env_int("RTC_SCREENSHOT_MAX_CONCURRENT", 3),
            max_tasks=_env_int("RTC_SCREENSHOT_MAX_TASKS", 50),
            task_timeout_seconds=_env_float("RTC_SCREENSHOT_TIMEOUT_SECONDS", 120.0),
            max_retries=_env_int("RTC_SCREENSHOT_MAX_RETRIES", 1),
            language_preference=language_preference_from_env(),
            detail_style=os.environ.get("RTC_SCREENSHOT_STYLE", "detailed"),
            answer_provider="deepseek",
            answer_model=answer_stack_ready.client.model if answer_stack_ready is not None else None,
        )
        app.state.screenshot_runtime = screenshot_runtime
        partial_enabled = os.environ.get("RTC_PARTIAL_ANSWER", "0").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if app.state.answer_runtime is not None and partial_enabled:
            app.state.provisional_controller = ProvisionalAnswerController(
                runtime=app.state.answer_runtime,
                engine=app.state.detection,
                config=ProvisionalConfig(enabled=True),
                sources=app.state.question_sources,
                session_id=lambda: getattr(app.state.transcript_handler, "session_id", None),
            )
        else:
            app.state.provisional_controller = None
        app.state.started_at = time.monotonic()
        if runtime_path is not None:
            info = build_runtime_info(
                version=version,
                protocol=PROTOCOL_VERSION,
                host=config.server.host,
                port=int(getattr(app.state, "port", 0)),
                token=token,
                mode=config.mode,
                data_dir=data_dir,
            )
            hardened = write_runtime_file(runtime_path, info)
            logger.info(
                "runtime file written",
                extra={"path": str(runtime_path), "hardened": hardened, "mode": config.mode},
            )
        logger.info("core started", extra={"version": version, "database": str(config.database_path(data_dir))})
        try:
            yield
        finally:
            active_screenshot_runtime = getattr(app.state, "screenshot_runtime", None)
            if active_screenshot_runtime is not None:
                try:
                    await active_screenshot_runtime.close()
                except Exception:
                    logger.exception("screenshot runtime close failed")
            if getattr(app.state, "answer_stack", None) is not None:
                await app.state.answer_stack.close()
            await controller.shutdown()
            if asr_coordinator is not None:
                await asr_coordinator.stop()
            handler = getattr(app.state, "transcript_handler", None)
            if handler is not None:
                await handler.stop(reason="shutdown")
            await app.state.audio.pipeline.stop()
            await broadcast(make_asr_status(state=app.state.asr.state.value, since=app.state.asr.since_ms))
            close(database)
            if runtime_path is not None:
                remove_runtime_file(runtime_path)
            logger.info("core stopped")

    app = FastAPI(
        title="RealTime Copilot Core",
        version=version,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.connections = 0
    app.state.roles = {}
    app.state.port = 0
    app.state.audio = AudioHub(config.audio)
    app.state.audio_discovery = AudioDiscoveryService(
        config.capture.sidecar_command,
        logger=get_logger("copilot_core.audio_discovery"),
    )
    app.state.audio_sources = AudioSourceManager(
        app.state.audio_discovery,
        logger=get_logger("copilot_core.audio_sources"),
    )
    app.state.detection = QuestionEngine()
    app.state.final_guard = FinalGuard()
    app.state.answer_publisher = AnswerEventPublisher()
    app.state.answer_runtime = None
    app.state.provisional_controller = None
    app.state.latency = latency
    app.state.screenshot_latency = screenshot_latency
    app.state.screenshot_runtime = None
    app.state.question_sources = {
        item.strip().lower()
        for item in os.environ.get("RTC_QUESTION_SOURCES", "loopback").split(",")
        if item.strip()
    } or {"loopback"}
    asr_coordinator: AsrCoordinator | None = None
    provider_name = os.environ.get("RTC_ASR_PROVIDER")
    if provider_name:
        try:
            key_env = (
                "DASHSCOPE_API_KEY"
                if provider_name == "aliyun"
                else "DEEPGRAM_API_KEY"
                if provider_name == "deepgram"
                else "ASR_API_KEY"
            )
            provider_config = AsrProviderConfig(
                name=provider_name,
                language=os.environ.get("RTC_ASR_LANGUAGE", "zh-CN"),
                api_key_env=key_env,
                model=os.environ.get("RTC_ASR_MODEL") or None,
                workspace_id=(
                    os.environ.get("DASHSCOPE_WORKSPACE_ID")
                    or os.environ.get("RTC_ASR_WORKSPACE_ID")
                ),
            )
            asr_coordinator = AsrCoordinator(
                pipeline=app.state.audio.pipeline,
                tickets=tickets,
                provider_factory=lambda: AsrRegistry.create(provider_config),
                broadcast=asr_events,
                logger=get_logger("copilot_core.asr"),
                latency=latency,
            )
        except Exception:
            get_logger("copilot_core.asr").exception("asr coordinator creation failed")
    app.state.asr_coordinator = asr_coordinator

    async def on_capture_start(generation: int) -> None:
        handler = getattr(app.state, "transcript_handler", None)
        if handler is not None:
            try:
                await handler.start(
                    f"sess_{uuid.uuid4().hex}",
                    generation=generation,
                    mode=config.mode,
                )
            except Exception:
                logger.exception("transcript session start failed")
        if asr_coordinator is not None:
            await asr_coordinator.start(generation)

    async def on_capture_stop() -> None:
        handler = getattr(app.state, "transcript_handler", None)
        runtime = getattr(app.state, "answer_runtime", None)
        provisional = getattr(app.state, "provisional_controller", None)
        if provisional is not None:
            try:
                await provisional.reset()
            except Exception:
                logger.exception("provisional reset failed")
        if runtime is not None and handler is not None and handler.session_id is not None:
            try:
                release = getattr(runtime, "release_session", None)
                if release is not None:
                    await release(handler.session_id)
                else:
                    await runtime.cancel_session(handler.session_id)
            except Exception:
                logger.exception("answer session cancel failed")
        try:
            if asr_coordinator is not None:
                await asr_coordinator.stop()
        finally:
            handler = getattr(app.state, "transcript_handler", None)
            if handler is not None:
                try:
                    await handler.stop(reason="capture_stopped")
                except Exception:
                    logger.exception("transcript session stop failed")

    controller = CaptureController(
        config=config.capture,
        tickets=tickets,
        logger=get_logger("copilot_core.capture"),
        broadcast=broadcast,
        source_stats=lambda: app.state.audio.snapshot()["sources"],
        source_manager=app.state.audio_sources,
        audio_stats=lambda: app.state.audio.snapshot(),
        on_capture_start=on_capture_start,
        on_capture_stop=on_capture_stop,
    )

    app.state.asr = AsrStatusTracker()
    app.state.capture = controller
    app.state.asr_events = asr_events
    app.state.transcript_start = on_capture_start
    app.state.transcript_stop = on_capture_stop
    app.state.transcript_handler = None

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        """健康检查。

        Returns:
            200 表示数据库可用；503 表示降级。
        """
        started_at = getattr(app.state, "started_at", None)
        uptime_ms = int((time.monotonic() - started_at) * 1000) if started_at is not None else 0
        database_ok = True
        try:
            app.state.db.execute("SELECT 1")
        except sqlite3.Error:
            database_ok = False
        try:
            body = {
            "status": "ok" if database_ok else "degraded",
            "version": version,
            "protocol": PROTOCOL_VERSION,
            "mode": config.mode,
            "uptimeMs": uptime_ms,
            "connections": int(app.state.connections),
            "roles": dict(app.state.roles),
            "audio": app.state.audio.snapshot(),
            "capture": controller.snapshot(),
            "asr": (
                app.state.asr_coordinator.snapshot()
                if getattr(app.state, "asr_coordinator", None) is not None
                else None
            ),
            "transcript": (
                app.state.transcript_handler.snapshot()
                if getattr(app.state, "transcript_handler", None) is not None
                else None
            ),
            "process": process_memory(),
            "database": "ok" if database_ok else "error",
            }
            return JSONResponse(body, status_code=200 if database_ok else 503)
        except Exception:
            logger.exception("healthz failed")
            return JSONResponse({"status": "error", "error": "internal_error"}, status_code=500)

    async def require_resume_token(x_copilot_token: str = Header(default="")) -> None:
        if not hmac.compare_digest(x_copilot_token, token):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/api/answer/status")
    def answer_status(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        stack = getattr(app.state, "answer_stack", None)
        if stack is None:
            return {"configured": False, "state": "NOT_CONFIGURED", "model": None, "lastError": None}
        error = stack.client.last_error
        return {
            "configured": True,
            "state": error.code.upper() if error is not None else "CONFIGURED",
            "model": stack.client.model,
            "lastError": None if error is None else {"code": error.code, "status": error.status, "retryable": error.retryable},
        }

    @app.get("/api/latency/metrics")
    def latency_metrics(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        """V2.1.1 端到端延迟指标（T0–T7）；真实 Provider / 真实语音未验证时数值不代表真实面试。"""
        runtime = getattr(app.state, "answer_runtime", None)
        provisional = getattr(app.state, "provisional_controller", None)
        coordinator = getattr(app.state, "asr_coordinator", None)
        return {
            "endToEnd": latency.metrics(),
            "runtime": runtime.metrics() if runtime is not None else None,
            "provisional": provisional.metrics() if provisional is not None else None,
            "asr": coordinator.snapshot() if coordinator is not None else None,
            "screenshot": {
                "runtime": (
                    app.state.screenshot_runtime.metrics()
                    if getattr(app.state, "screenshot_runtime", None) is not None
                    else None
                ),
                "latency": screenshot_latency.metrics(),
            },
        }

    @app.post("/api/latency/client")
    async def report_client_latency(
        payload: dict[str, Any],
        _: None = Depends(require_resume_token),
    ) -> dict[str, bool]:
        """桌面端上报 T6（Electron 收到首个可读 answer.delta）与 T7（悬浮窗首段答案实际显示）。"""
        request_id = str(payload.get("requestId") or "").strip()
        if not request_id:
            raise HTTPException(status_code=400, detail="request_id_required")
        try:
            received = float(payload.get("receivedAtMs"))
            displayed = float(payload.get("displayedAtMs"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid_timestamps") from None
        recorded = latency.mark_client(
            request_id, received_at_ms=received, displayed_at_ms=displayed
        )
        return {"recorded": recorded}

    # ------------------------------------------------------------ V2.2 音频来源管理

    def _audio_snapshot_for_ui(base: dict[str, Any]) -> dict[str, Any]:
        return app.state.audio_sources.decorate(
            base,
            controller.snapshot(),
            app.state.audio.snapshot(),
        )

    def _audio_select_error(exc: SourcePlanError) -> HTTPException:
        status_code = 404 if exc.code in ("source_not_found", "device_not_found") else 400
        return HTTPException(status_code=status_code, detail={"code": exc.code, "message": exc.message})

    @app.get("/api/audio/sources")
    async def audio_sources(
        refresh: bool = False,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        """发现 Windows 音频设备、应用音频会话、腾讯会议与进程级兼容性（带 TTL 缓存）。"""
        snapshot = await app.state.audio_discovery.scan(force=refresh)
        return _audio_snapshot_for_ui(snapshot)

    @app.post("/api/audio/scan")
    async def audio_scan(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        """强制重新扫描音频来源。"""
        snapshot = await app.state.audio_discovery.scan(force=True)
        return _audio_snapshot_for_ui(snapshot)

    @app.post("/api/audio/select")
    async def audio_select(
        payload: Annotated[dict[str, Any] | None, Body()] = None,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        """设置采集策略/手动来源；不自动重启正在进行的采集。"""
        payload = payload or {}
        snapshot = await app.state.audio_discovery.scan()
        capturing = controller.state in (CaptureState.STARTING, CaptureState.CAPTURING)
        try:
            await app.state.audio_sources.select(payload, snapshot=snapshot, capturing=capturing)
        except SourcePlanError as exc:
            raise _audio_select_error(exc) from exc
        return _audio_snapshot_for_ui(snapshot)

    @app.get("/api/audio/status")
    async def audio_status(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        """实时采集状态、来源元数据、回退记录与音量/帧统计（不触发子进程扫描）。"""
        return app.state.audio_sources.status(controller.snapshot(), app.state.audio.snapshot())

    @app.post("/api/audio/switch")
    async def audio_switch(
        payload: Annotated[dict[str, Any] | None, Body()] = None,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        """显式切换采集来源/模式：先完整停止旧会话，再按当前策略启动新会话。"""
        payload = payload or {}
        selection_payload = {
            key: payload[key]
            for key in ("policy", "sourceId", "processId", "deviceId")
            if key in payload
        }
        snapshot = await app.state.audio_discovery.scan()
        capturing = controller.state in (CaptureState.STARTING, CaptureState.CAPTURING)
        if selection_payload:
            try:
                await app.state.audio_sources.select(selection_payload, snapshot=snapshot, capturing=capturing)
            except SourcePlanError as exc:
                raise _audio_select_error(exc) from exc

        current = controller.snapshot()
        request_mic = payload.get("mic") if isinstance(payload.get("mic"), dict) else {}
        mic_enabled = (
            request_mic["enabled"]
            if isinstance(request_mic.get("enabled"), bool)
            else bool(current.get("micEnabled", False))
        )
        mic_device_id = request_mic.get("deviceId") if isinstance(request_mic.get("deviceId"), str) else None
        allow_fallback = payload.get("allowFallback") if isinstance(payload.get("allowFallback"), bool) else None
        mic_options = (
            MicOptions(enabled=mic_enabled, device_id=mic_device_id)
            if mic_device_id
            else MicOptions(enabled=mic_enabled)
        )
        start_payload = CaptureStartPayload(
            loopback=LoopbackOptions(),
            mic=mic_options,
            allow_fallback=allow_fallback,
        )
        event = SimpleNamespace(request_id=None, payload=start_payload)
        await controller.restart(event)
        return _audio_snapshot_for_ui(snapshot)

    def _require_screenshot_runtime() -> ScreenshotRuntime:
        runtime = getattr(app.state, "screenshot_runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="screenshot_runtime_unavailable")
        return runtime

    @app.get("/api/screenshot/config")
    def screenshot_config(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        runtime = getattr(app.state, "screenshot_runtime", None)
        runtime_metrics = runtime.metrics() if runtime is not None else None
        payload = describe_screenshot_ai()
        payload.update(
            {
                "languagePreference": language_preference_from_env(),
                "detailStyle": os.environ.get("RTC_SCREENSHOT_STYLE", "detailed"),
                "limits": {
                    "maxImages": MAX_IMAGES,
                    "maxImageBytes": MAX_IMAGE_BYTES,
                    "maxTotalBytes": MAX_TOTAL_BYTES,
                    "maxConcurrent": runtime_metrics["maxConcurrent"] if runtime_metrics else 3,
                    "taskTimeoutSeconds": runtime_metrics["taskTimeoutSeconds"] if runtime_metrics else 120.0,
                },
                "runtime": runtime_metrics,
            }
        )
        return payload

    @app.post("/api/screenshot/analyze")
    async def analyze_screenshot(
        payload: dict[str, Any],
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        runtime = _require_screenshot_runtime()
        try:
            raw_request_id = payload.get("requestId")
            if raw_request_id is not None and not isinstance(raw_request_id, str):
                raise ScreenshotRuntimeError("invalid_request_id", "requestId 格式无效")
            images = _parse_screenshot_images(payload.get("images"))
            mode = str(payload.get("mode") or "region")
            captured_at = _parse_screenshot_timestamp(payload.get("capturedAt"))
            triggered_at = _parse_screenshot_timestamp(payload.get("triggeredAt"))
            raw_preference = payload.get("languagePreference")
            language_preference = (
                str(raw_preference).strip()[:32]
                if isinstance(raw_preference, str) and raw_preference.strip()
                else None
            )
            style = payload.get("style")
            request_id = await runtime.analyze(
                images,
                request_id=raw_request_id,
                mode=mode,
                captured_at=captured_at,
                triggered_at=triggered_at,
                language_preference=language_preference,
                style=style,
                force_vision=bool(payload.get("forceVision", False)),
            )
        except ScreenshotRuntimeError as exc:
            raise _screenshot_http_error(exc) from exc
        task = runtime.status(request_id)
        return {"requestId": request_id, "state": task["state"] if task is not None else "preprocessing"}

    @app.get("/api/screenshot/history")
    def screenshot_history(
        limit: int = 20,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        runtime = _require_screenshot_runtime()
        return {"items": runtime.history(limit=limit)}

    @app.delete("/api/screenshot/history")
    def clear_screenshot_history(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        runtime = _require_screenshot_runtime()
        return {"cleared": runtime.clear_history()}

    @app.post("/api/screenshot/latency/client")
    async def report_screenshot_latency(
        payload: dict[str, Any],
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        request_id = str(payload.get("requestId") or "").strip()
        if not request_id:
            raise HTTPException(status_code=400, detail="request_id_required")
        try:
            received = payload.get("receivedAtMs")
            displayed = payload.get("displayedAtMs")
            received_value = float(received) if received is not None else None
            displayed_value = float(displayed) if displayed is not None else None
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid_timestamps") from None
        if received_value is None and displayed_value is None:
            raise HTTPException(status_code=400, detail="invalid_timestamps")
        tracker: ScreenshotLatencyTracker = app.state.screenshot_latency
        recorded = tracker.mark_client(
            request_id, received_at_ms=received_value, displayed_at_ms=displayed_value
        )
        if not recorded:
            raise HTTPException(status_code=404, detail="screenshot_task_not_found")
        return {"recorded": True}

    @app.post("/api/screenshot/{request_id}/cancel")
    async def cancel_screenshot(
        request_id: str,
        payload: dict[str, Any] | None = None,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        runtime = _require_screenshot_runtime()
        if runtime.status(request_id) is None:
            raise HTTPException(status_code=404, detail="screenshot_not_found")
        reason = "user_cancelled"
        if isinstance(payload, dict) and isinstance(payload.get("reason"), str) and payload["reason"].strip():
            reason = payload["reason"].strip()[:128]
        cancelled = await runtime.cancel(request_id, reason=reason)
        status = runtime.status(request_id)
        return {
            "cancelled": cancelled,
            "state": status["state"] if status is not None else None,
        }

    @app.post("/api/screenshot/{request_id}/follow-up")
    async def screenshot_follow_up(
        request_id: str,
        payload: dict[str, Any],
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        runtime = _require_screenshot_runtime()
        question = payload.get("question")
        if not isinstance(question, str):
            raise HTTPException(
                status_code=400,
                detail={"code": "question_required", "message": "请输入追问内容"},
            )
        raw_request_id = payload.get("requestId")
        if raw_request_id is not None and not isinstance(raw_request_id, str):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_request_id", "message": "requestId 格式无效"},
            )
        style = payload.get("style")
        if style is not None and style not in ("detailed", "concise"):
            raise HTTPException(
                status_code=400,
                detail={"code": "unknown_style", "message": "不支持的截图回答风格"},
            )
        try:
            child_id = await runtime.follow_up(
                request_id,
                question,
                request_id=raw_request_id,
                style=style,
            )
        except ScreenshotRuntimeError as exc:
            raise _screenshot_http_error(exc) from exc
        task = runtime.status(child_id)
        return {
            "requestId": child_id,
            "parentRequestId": request_id,
            "state": task["state"] if task is not None else "answering",
        }

    @app.post("/api/screenshot/{request_id}/regenerate")
    async def regenerate_screenshot(
        request_id: str,
        payload: dict[str, Any] | None = None,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        runtime = _require_screenshot_runtime()
        body = payload if isinstance(payload, dict) else {}
        raw_request_id = body.get("requestId")
        if raw_request_id is not None and not isinstance(raw_request_id, str):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_request_id", "message": "requestId 格式无效"},
            )
        style = body.get("style")
        if style is not None and style not in ("detailed", "concise"):
            raise HTTPException(
                status_code=400,
                detail={"code": "unknown_style", "message": "不支持的截图回答风格"},
            )
        raw_preference = body.get("languagePreference")
        language_preference = (
            str(raw_preference).strip()[:32]
            if isinstance(raw_preference, str) and raw_preference.strip()
            else None
        )
        try:
            child_id = await runtime.regenerate(
                request_id,
                request_id=raw_request_id,
                style=style,
                language_preference=language_preference,
            )
        except ScreenshotRuntimeError as exc:
            raise _screenshot_http_error(exc) from exc
        task = runtime.status(child_id)
        return {
            "requestId": child_id,
            "parentRequestId": request_id,
            "state": task["state"] if task is not None else "answering",
        }

    @app.get("/api/screenshot/{request_id}")
    def screenshot_status(
        request_id: str,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        runtime = _require_screenshot_runtime()
        task = runtime.status(request_id)
        if task is None:
            raise HTTPException(status_code=404, detail="screenshot_not_found")
        return task

    @app.post("/api/answers/cancel")
    async def cancel_answer_legacy(payload: dict[str, Any], _: None = Depends(require_resume_token)) -> dict[str, bool]:
        request_id = str(payload.get("requestId") or "").strip()
        if not request_id:
            raise HTTPException(status_code=400, detail="request_id_required")
        runtime = getattr(app.state, "answer_runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="answer_runtime_not_configured")
        return {"cancelled": await runtime.cancel(request_id, reason="user_cancelled")}

    @app.get("/api/knowledge/search")
    def search_knowledge(
        q: str,
        project_id: str | None = None,
        source_type: str | None = None,
        limit: int = 10,
        _: None = Depends(require_resume_token),
    ) -> list[dict[str, Any]]:
        return KnowledgeStore(app.state.db).search(
            q, project_id=project_id, source_type=source_type, limit=min(limit, 50)
        )

    @app.post("/api/rag/context")
    def rag_context(
        payload: dict[str, Any],
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        text = str(payload.get("question") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="question_required")
        engine = QuestionEngine(generation=1)
        question, detection = engine.submit_text(text)
        rag = build_rag_context(
            query=text,
            store=KnowledgeStore(app.state.db),
            project_id=payload.get("projectId") or None,
        )
        return {
            "detected": bool(detection and detection.is_question),
            "projectEvidence": rag.project_evidence,
            "technicalKnowledge": rag.technical_knowledge,
            "citations": rag.citations,
            "missing": rag.missing,
            "questionId": question.id if question else None,
        }

    @app.get("/api/resumes")
    def list_resumes(_: None = Depends(require_resume_token)) -> list[dict[str, Any]]:
        return [item.model_dump(mode="json") for item in ResumeStore(app.state.db).list()]

    @app.get("/api/resumes/active")
    def active_resume(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        resume = ResumeStore(app.state.db).active()
        if resume is None:
            raise HTTPException(status_code=404, detail="no active resume")
        return resume.model_dump(mode="json")

    @app.post("/api/resumes")
    async def upload_resume(file: UploadFile, _: None = Depends(require_resume_token)) -> dict[str, Any]:
        raw = await file.read(5 * 1024 * 1024 + 1)
        if len(raw) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="file_too_large")
        safe = sanitize_filename(file.filename or "resume")
        directory = data_dir / "resumes"
        directory.mkdir(parents=True, exist_ok=True)
        # 文件名由内容哈希派生，删除简历时可按 file_hash 精确定位并清理。
        target = directory / f"{hashlib.sha256(raw).hexdigest()[:16]}_{safe}"
        target.write_bytes(raw)
        try:
            resume = ingest_resume(target, file_name=safe, store=ResumeStore(app.state.db))
        except ResumeFileError as error:
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=error.code) from error
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return resume.model_dump(mode="json")

    @app.get("/api/resumes/{resume_id}")
    def get_resume(resume_id: str, _: None = Depends(require_resume_token)) -> dict[str, Any]:
        resume = ResumeStore(app.state.db).get(resume_id)
        if resume is None:
            raise HTTPException(status_code=404, detail="resume_not_found")
        return resume.model_dump(mode="json")

    @app.delete("/api/resumes/{resume_id}")
    def delete_resume(resume_id: str, _: None = Depends(require_resume_token)) -> dict[str, bool]:
        store = ResumeStore(app.state.db)
        resume = store.get(resume_id)
        if resume is None:
            raise HTTPException(status_code=404, detail="resume_not_found")
        project_ids = [project.id for project in resume.projects]
        if not store.delete(resume_id):
            raise HTTPException(status_code=404, detail="resume_not_found")
        # 级联清理：项目知识块 + 上传的原始文件（若没有其他简历引用同一文件哈希）。
        KnowledgeStore(app.state.db).delete_by_projects(project_ids)
        # V2.1：清理因删除简历而失去项目关联的 GitHub 仓库及其知识块/快照/分析报告（外键级联）。
        github_store = GitHubStore(app.state.db)
        orphans = github_store.orphan_repository_ids()
        if orphans:
            knowledge_store = KnowledgeStore(app.state.db)
            for repository_id in orphans:
                knowledge_store.delete_by_repository(repository_id)
            github_store.delete_repositories(orphans)
        if not any(other.file_hash == resume.file_hash for other in store.list()):
            target = data_dir / "resumes" / f"{resume.file_hash[:16]}_{resume.file_name}"
            target.unlink(missing_ok=True)
        return {"deleted": True}

    @app.post("/api/resumes/{resume_id}/activate")
    def activate_resume(resume_id: str, _: None = Depends(require_resume_token)) -> dict[str, bool]:
        if not ResumeStore(app.state.db).set_active(resume_id):
            raise HTTPException(status_code=404, detail="resume_not_found")
        return {"active": True}

    @app.patch("/api/resume-projects/{project_id}")
    def update_resume_project(project_id: str, update: ResumeProjectUpdate, _: None = Depends(require_resume_token)) -> dict[str, Any]:
        project = ResumeStore(app.state.db).update_project(project_id, update)
        if project is None:
            raise HTTPException(status_code=404, detail="project_not_found")
        return project.model_dump(mode="json")

    @app.post("/api/resume-projects/{project_id}/confirm")
    def confirm_resume_project(project_id: str, _: None = Depends(require_resume_token)) -> dict[str, Any]:
        project = ResumeStore(app.state.db).confirm_project(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="project_not_found")
        return project.model_dump(mode="json")

    @app.get("/api/profile")
    def get_profile(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        profile = build_profile(app.state.db)
        if profile is None:
            raise HTTPException(status_code=404, detail="no_active_resume")
        return profile.to_dict()

    @app.get("/api/data/export")
    def export_user_data(_: None = Depends(require_resume_token)) -> dict[str, Any]:
        """导出本机用户数据（简历/知识库/仓库/转写历史）；不包含任何密钥。"""
        db = app.state.db

        def rows(sql: str) -> list[dict[str, Any]]:
            return [dict(row) for row in db.execute(sql).fetchall()]

        profile = build_profile(db)
        return {
            "version": 1,
            "exportedAt": int(time.time() * 1000),
            "resumes": [resume.model_dump(mode="json") for resume in ResumeStore(db).list()],
            "knowledge": rows(
                "SELECT chunk_id, project_id, repository_id, commit_sha, source_type, file_path, "
                "symbol_name, start_line, end_line, content FROM knowledge_chunks ORDER BY chunk_id"
            ),
            "repositories": rows(
                "SELECT id, full_name, html_url, description, language, default_branch, commit_sha, "
                "pushed_at FROM repositories ORDER BY id"
            ),
            "projectRepositories": rows(
                "SELECT project_id, repository_id, score, reason, state "
                "FROM project_repositories ORDER BY project_id, repository_id"
            ),
            "transcripts": rows(
                "SELECT session_id, generation, segment_id, source, start_ts_ns, end_ts_ns, text, "
                "revision, provider, created_at FROM transcript_segments ORDER BY start_ts_ns"
            ),
            "sessions": rows("SELECT * FROM meeting_sessions ORDER BY started_at"),
            "profile": profile.to_dict() if profile is not None else None,
            "screenshotHistory": (
                app.state.screenshot_runtime.history(limit=50)
                if getattr(app.state, "screenshot_runtime", None) is not None
                else []
            ),
        }

    @app.delete("/api/data")
    async def delete_user_data(
        confirm: bool = False,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        """清空本机全部用户数据（必须显式 confirm=true）；保留其余设置与 schema 元数据。"""
        if not confirm:
            raise HTTPException(status_code=400, detail="confirm_required")
        db = app.state.db
        deleted: dict[str, int] = {}
        for table in (
            "knowledge_chunks",
            "analysis_reports",
            "repository_snapshots",
            "project_repositories",
            "repositories",
            "resume_projects",
            "resumes",
            "transcript_segments",
            "meeting_sessions",
        ):
            cursor = db.execute(f"DELETE FROM {table}")  # 表名来自固定白名单
            deleted[table] = int(cursor.rowcount)
        # 清除可能指向已删除简历的 active_resume_id，避免遗留失效关联。
        db.execute("DELETE FROM settings WHERE key='active_resume_id'")
        files_removed = 0
        directory = data_dir / "resumes"
        if directory.is_dir():
            for item in directory.iterdir():
                if item.is_file():
                    item.unlink(missing_ok=True)
                    files_removed += 1
        # V2.1：同步清空内存中的问题/转写/回答历史，避免只清数据库而内存仍保留敏感文本。
        app.state.detection.clear()
        provisional = getattr(app.state, "provisional_controller", None)
        if provisional is not None:
            await provisional.reset()
        latency.clear()
        runtime = getattr(app.state, "answer_runtime", None)
        if runtime is not None and hasattr(runtime, "clear_all"):
            await runtime.clear_all()
        screenshot_runtime = getattr(app.state, "screenshot_runtime", None)
        if screenshot_runtime is not None:
            await screenshot_runtime.clear_all()
        if getattr(app.state, "screenshot_latency", None) is not None:
            app.state.screenshot_latency.clear()
        handler = getattr(app.state, "transcript_handler", None)
        if handler is not None and handler.active:
            await handler.stop(reason="data_cleared")
        return {"deleted": deleted, "filesRemoved": files_removed, "memoryCleared": True}

    def _github_client() -> GitHubClient:
        return GitHubClient(token=os.environ.get("GITHUB_TOKEN") or None)

    @app.get("/api/github/links")
    def github_links(
        project_id: str,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        return {"items": GitHubStore(app.state.db).links(project_id)}

    @app.post("/api/github/links")
    async def link_github_repository(
        payload: dict[str, Any],
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        project_id = str(payload.get("projectId") or "").strip()
        if not project_id:
            raise HTTPException(status_code=400, detail="project_required")
        if not project_exists(app.state.db, project_id):
            raise HTTPException(status_code=404, detail="project_not_found")
        target = parse_target(
            full_name=payload.get("fullName") or None,
            repo_url=payload.get("repoUrl") or None,
        )
        if target is None:
            raise HTTPException(status_code=400, detail="invalid_repository")
        client = _github_client()
        try:
            repository = await client.get_repo(*target)
        except GitHubError as error:
            raise HTTPException(status_code=502, detail=error.code) from error
        finally:
            await client.close()
        store = GitHubStore(app.state.db)
        repository_id = store.upsert_repository(repository)
        store.link(
            project_id=project_id,
            repository_id=repository_id,
            score=0.0,
            reason="manual_link",
            state="DISCOVERED",
        )
        return {"repositoryId": repository_id, "links": store.links(project_id)}

    @app.post("/api/github/analyze")
    async def analyze_github(
        payload: dict[str, Any],
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        """静态分析 GitHub 仓库并写入知识库；只读公开内容，不执行代码。"""
        project_id = str(payload.get("projectId") or "").strip()
        if not project_id:
            raise HTTPException(status_code=400, detail="project_required")
        target = parse_target(
            full_name=payload.get("fullName") or None,
            repo_url=payload.get("repoUrl") or None,
        )
        if target is None:
            raise HTTPException(status_code=400, detail="invalid_repository")
        client = _github_client()
        try:
            return await analyze_github_repository(
                client=client,
                connection=app.state.db,
                project_id=project_id,
                full_name=payload.get("fullName") or None,
                repo_url=payload.get("repoUrl") or None,
                ref=payload.get("ref") or None,
            )
        except LookupError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except GitHubError as error:
            raise HTTPException(status_code=502, detail=error.code) from error
        finally:
            await client.close()

    @app.get("/api/asr/revisions")
    def asr_revisions(
        limit: int = 50,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        """受鉴权接口：查看最近的转写修订记录（原始识别结果 + 修订结果）。"""
        coordinator = getattr(app.state, "asr_coordinator", None)
        manager = getattr(coordinator, "manager", None) if coordinator is not None else None
        items = manager.revisions(limit=min(limit, 100)) if manager is not None else []
        return {"items": items}

    def _require_runtime() -> Any:
        runtime = getattr(app.state, "answer_runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="answer_runtime_unavailable")
        return runtime

    @app.get("/api/answers")
    def list_answers(
        session_id: str | None = None,
        limit: int = 10,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        runtime = _require_runtime()
        handler = getattr(app.state, "transcript_handler", None)
        sid = session_id or getattr(handler, "session_id", None) or "standalone"
        return {"sessionId": sid, "items": runtime.history(sid, limit=min(limit, 50))}

    @app.get("/api/answers/{request_id}")
    def get_answer(request_id: str, _: None = Depends(require_resume_token)) -> dict[str, Any]:
        status = _require_runtime().status(request_id)
        if status is None:
            raise HTTPException(status_code=404, detail="answer_not_found")
        return status

    @app.post("/api/answers/{request_id}/cancel")
    async def cancel_answer(request_id: str, _: None = Depends(require_resume_token)) -> dict[str, Any]:
        runtime = _require_runtime()
        if runtime.status(request_id) is None:
            raise HTTPException(status_code=404, detail="answer_not_found")
        return {"cancelled": await runtime.cancel(request_id)}

    @app.post("/api/answers/{request_id}/regenerate")
    async def regenerate_answer(
        request_id: str,
        payload: dict[str, Any] | None = None,
        _: None = Depends(require_resume_token),
    ) -> dict[str, Any]:
        runtime = _require_runtime()
        body = payload or {}
        style = body.get("style") or body.get("mode")
        if style is not None and style not in (
            "natural",
            "concise",
            "detailed",
            "technical",
            "plain",
            "star",
        ):
            raise HTTPException(status_code=400, detail="unknown_style")
        new_id = await runtime.regenerate(request_id, answer_style=style)
        if new_id is None:
            raise HTTPException(status_code=404, detail="answer_not_found")
        return {"requestId": new_id}

    @app.websocket("/ws/v1/events")
    async def events(websocket: WebSocket) -> None:
        """事件通道：一条连接对应一个客户端角色。"""

        app.state.connections += 1
        connection: EventConnection | None = None

        def on_authenticated(role: str) -> None:
            app.state.roles[role] = app.state.roles.get(role, 0) + 1
            if role in ("ui", "bridge") and connection is not None:
                ui_connections.add(connection)

        connection = EventConnection(
            websocket,
            config=config,
            token=token,
            version=version,
            logger=logger,
            on_authenticated=on_authenticated,
            audio_hub=app.state.audio,
            capture=controller,
            tickets=tickets,
            answer_publisher=app.state.answer_publisher,
            answer_session=lambda: getattr(app.state.transcript_handler, "session_id", None),
        )
        try:
            await connection.run()
        finally:
            ui_connections.discard(connection)
            app.state.connections -= 1
            role = connection.role
            if role is not None:
                app.state.roles[role] = max(0, app.state.roles.get(role, 1) - 1)

    return app
