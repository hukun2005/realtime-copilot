# RealTime Copilot 项目状态（唯一事实入口）

> 更新：2026-12-28（V2.0 全部能力、V2.1 PR #55–#62、V2.1.1 PR #63、V2.1.2 PR #64、V2.2 截图问答 PR #65–#70 均已合并到 `main`，main 基线 `95b8f45`；**V2.2 音频采集专项 PR #71–#74 按依赖栈拆分待审查（#71 preload 修复 → #72 发现能力 → #73 进程级采集/回退/协议 → #74 Core 来源管理 + Electron UI + 测试/文档），未经授权不合并、不发布安装包**）。
> 本文件是功能完成度的统一入口；README / TEST_PLAN / IMPLEMENTATION_PLAN 中的状态以本文件为准。
> 配套文档：[AUDIT_V2.md](AUDIT_V2.md)（审计，含 V2.1 缺陷清单）、[PERFORMANCE.md](PERFORMANCE.md)（性能/资源/评测/T0–T7 延迟规范）、[ACCEPTANCE_V2.md](ACCEPTANCE_V2.md)（Windows 实机验收清单）、[DELIVERY_V2_1.md](DELIVERY_V2_1.md)（V2.1 交付报告与 V2.1.2 治理摘要）。

## 1. 状态定义

| 状态 | 含义 |
|---|---|
| NOT_STARTED | 未开始，仓库中无实现 |
| IN_PROGRESS | 已有部分实现，尚未形成完整闭环 |
| IMPLEMENTED | 代码已实现，但缺少可复现的自动化测试证据 |
| TESTED | 自动化测试通过（mock / 合成数据 / 本地进程） |
| VERIFIED | 在真实 Windows 环境、真实设备、真实服务上验证通过，并有记录 |
| BLOCKED | 存在外部阻塞（缺 Key / 缺真实数据 / 缺实机条件） |

**IMPLEMENTED ≠ TESTED ≠ VERIFIED。** 没有真实环境证据的能力一律不得标 VERIFIED。

## 2. 基线测试证据（2026-12-28，本机 Windows，V2.2 PR6 分支）

| 范围 | 命令 | 结果 |
|---|---|---|
| Python（Core） | `.venv\Scripts\python.exe -m pytest -q services/copilot-core/tests` | **797 passed, 3 skipped**（V2.2 截图 83 个用例 + 音频专项新增 4 个测试文件：`test_audio_discovery.py` / `test_audio_source_manager.py` / `test_capture_source_manager.py` / `test_audio_api_v22.py` 共 42 个用例；另扩展 `capture_harness.py`） |
| Python 静态检查 | `.venv\Scripts\python.exe -m ruff check .` | All checks passed |
| C# 音频进程 | `dotnet test services/audio-capture/tests/AudioCapture.Tests.csproj -c Release --nologo`（隔离 `LOCALAPPDATA`） | **111 passed**（V2.2 音频新增 `AudioDiscoveryTests` 12 个 + `ProcessLoopbackCaptureSourceTests` + `CaptureOptionsTests` / `FrameStreamerTests` 扩展） |
| 协议（TypeScript） | `pnpm -C packages/protocol test` | **44 passed**（V2.2 截图 7 事件与 fixtures；音频新增 `audio.status.process-fallback.json`、`capture.start.process.json` 场景 fixtures，Schema → TS/Python 生成一致） |
| 桌面（Vue/主进程逻辑） | `pnpm -C apps/desktop test` | **118 passed（16 文件）**（V2.2 新增截图测试 + `audio-helpers.test.ts` 5 用例 + preload 白名单新增 5 个音频通道双向断言） |
| 类型检查 / 桌面构建 | `pnpm -C apps/desktop run typecheck && pnpm -C apps/desktop build` | 通过 |
| Windows 端到端（音频专项） | `pwsh -NoProfile -File scripts/e2e-audio-sources.ps1`（真实 Core + 真实 sidecar + 真实 WASAPI） | **PASS**：真实设备/应用发现 → 进程级采集收到可听帧 → 目标进程退出自动回退系统回环并收到新可听帧 → 显式切换 `loopback_only` 旧 sidecar 退出 → 停止后 `idle` 且 sidecar 释放（详见 `docs/AUDIO_CAPTURE_V22.md` 第 7 节） |
| Windows 端到端（腾讯会议发现，Level 3 部分） | `pwsh -NoProfile -File scripts/e2e-audio-sources.ps1 -TestWeMeetDiscovery` | **PASS（仅发现）**：真实启动 WeMeet 客户端 → 扫描 `APP_FOUND`、`appFound=true`、含进程信息、`sessionFound=false`；测试后关闭。**不是 Level 4 会议语音采集** |
| Windows 30 分钟真实采集长稳 | `pwsh -NoProfile -File scripts/audio-soak.ps1 -Minutes 30 -OutputPath docs/reports/audio-soak-30m-loopback.json` | **PASS**（真实系统回环 + 静音真实 WASAPI 流，`simulated=false`；1801.0 s / 90018 帧 / 丢帧 0 / 重复 0 / 非法 0 / 中断 0；Core 内存 77.36→39.0 MB 峰值 77.69 MB，sidecar 64.3→61.96 MB 峰值 69.41 MB；停止后 idle 且 sidecar 退出）；60 分钟未执行 |
| Windows 端到端（smoke/control） | `pwsh -NoProfile -File scripts/e2e-smoke.ps1 -Seconds 3` 等 | 沿用第 6.4 节复测记录；V2.2 音频未改帧协议与 ASR 链路 |

> 注：V2.2 截图的 Python 用例均使用 FakeOcr / FakeVision / 注入流式 Engine，**不代表真实 OCR/Vision/DeepSeek 效果**；音频专项真实 Windows 证据仅代表 Level 3（真实设备/WASAPI/进程发现与进程级采集），**腾讯会议会议语音（Level 4）未执行，保持 BLOCKED**（见第 4、7.4 节）。

## 3. 功能状态清单

### 3.1 协议（packages/protocol）

| 功能 | 状态 | 实现位置 | 测试 | 已发现问题 / 备注 |
|---|---|---|---|---|
| 事件信封 / Schema 单一事实源 | TESTED | `schema/events.v1.json`、`src/index.ts`、`python/copilot_protocol/envelope.py` | `tests/protocol.spec.ts`、`test_protocol.py` | Schema → TS/Python 生成链可复现（生成后无 diff） |
| 音频帧 v1（28B 头 + 640B PCM） | TESTED | `audio-frame.v1.md`、`audio/frame.py`、C# `AudioFrameCodec` | `test_audio_frame.py`、C# `ProtocolTests` | — |
| Answer 事件协议（started/delta/completed/cancelled/failed/subscribe） | TESTED | `schema/events.v1.json`、`answering/protocol.py` | `test_answer_protocol.py`、`test_ws_answer.py`、`test_fast_response_v211.py` | **已修复**：Runtime 发出的 `answer.started` 缺 `questionType`、`answer.completed` 缺 `usage`，导致 `to_protocol` 校验失败、WS 答案流中断；`answer.cancelled.reason` 缺少内部原因 `review_rejected`（已扩展枚举并重新生成）。V2.1.1 为 `answer.started`/`answer.delta` 增加可选 `draft`；V2.1.2 为 `answer.completed`/`answer.cancelled` 增加可选 `draft`（向后兼容扩展，旧客户端忽略未知字段），用于已完成草稿保持草稿标记及撤销已完成草稿 |
| 协议版本兼容策略 | TESTED | `envelope.py`、`ws/connection.py` | `test_ws.py` | v1 内新增 `review_rejected` 为向后兼容扩展 |

### 3.2 Copilot Core（services/copilot-core）

| 功能 | 状态 | 实现位置 | 测试 | 已发现问题 / 备注 |
|---|---|---|---|---|
| FastAPI 应用装配 / `/healthz` | TESTED | `app.py` | `test_health.py` | `/healthz` 无鉴权（仅回环），暴露 `sidecarCommand` 等诊断字段，低风险，记录在安全清单 |
| WebSocket 鉴权 / 心跳 / 角色隔离 | TESTED | `ws/connection.py`、`security.py` | `test_ws.py`、`test_ws_audio.py` | — |
| 采集控制状态机 / sidecar 生命周期 | TESTED | `capture/controller.py`、`capture/state.py` | `test_capture_*.py` | 实机热插拔与设备切换 NOT_VERIFIED |
| 音频接收 / 限速 / 统计 | TESTED | `audio/*` | `test_audio_*.py` | — |
| ASR 运行时（Manager/协调器/Provider 注册表） | TESTED | `asr/*` | `test_asr*.py`、`test_aliyun*.py`、`test_deepgram*.py`、`test_asr_v2.py`、`test_asr_v21.py`、`test_fast_response_v211.py` | V2 已补：技术术语表 `asr/glossary.py`（空格/连写规范化 + 置信度/上下文门槛，保留原始与修订文本）、可重试错误重试、final 延迟 P50/P95、修订记录 `GET /api/asr/revisions`；V2.1 补数字规范化/partial 稳定性/延迟分解/过期片段/自适应句尾（`RTC_VAD_END_SILENCE_MS` 默认 300、`RTC_VAD_ADAPTIVE_END_SILENCE` 默认开）；V2.1.2 起 `SpeechSegment` 记录 `last_speech_end_ts_ns`/`vad_end_ts_ns`，T0 优先真实最后有效语音帧，缺失标记 `estimated`（不改变 VAD 切分行为）；成本（token/计费）统计仍缺 |
| 问题检测触发策略（双来源） | TESTED | `app.py` | `test_answer_runtime_app.py` | 默认仅 `loopback`（面试官）触发回答，`RTC_QUESTION_SOURCES=loopback,mic` 或 `all` 可显式开启麦克风；避免用户本人回答误触发 |
| 阿里云 Paraformer 实时 ASR | TESTED（真实 API：TTS 音频 PASS，见 BUILD_LOG） | `asr/aliyun.py` | `test_aliyun_*.py` | 真人会议识别质量 NOT_MEASURED |
| Deepgram Provider | TESTED（Mock/单测）；真实连接 BLOCKED（无 Key） | `asr/deepgram.py` | `test_deepgram_*.py` | — |
| 转写装配 / 缓冲 / SQLite 持久化 | TESTED | `transcript/*` | `test_transcript_*.py` | 原始识别结果与修订历史未单独保存 |
| 问题检测（规则/分类/追问/状态机） | TESTED | `detection/classifier.py`、`engine.py`、`followup.py`、`state.py` | `test_detection*.py`、`test_answer_engine_v2.py` | V2 已补细粒度主题（系统设计/算法/数据库/网络/OS/代码实现/项目架构/HR/行为/英文问句）与语言判断、追问链（root→last）；**双来源 ASR final 仍均触发检测（PR3 修复：默认仅 loopback）** |
| 流式回答任务（generation/取消/抢占） | TESTED | `answering/answer_runtime.py`、`models.py`、`publisher.py` | `test_answer_runtime.py`、`test_publisher.py`、`test_answer_engine_v2.py`、`test_fast_response_v211.py` | V2 已补：整体超时（`answer.failed code=timeout, retryable=true`）、会话历史/追问上下文注入、任务表自动清理、首 Token/取消延迟指标、旧答案覆盖计数恒 0；V2.1.1 默认 `review_mode="background"`、极速首段（`fast_mode` + 精简 Prompt）；V2.1.2 `confirm_provisional` 支持 RUNNING/COMPLETED 草稿、`revoke_provisional` 撤销已完成草稿并发送 `answer.cancelled{draft:true}`、`cancel(draft_outcome=...)` 标记替换/撤销、历史撤销条目清空正文并 `revoked=true` |
| Review 门禁（DeepSeek 结构化 Review + 降级） | TESTED（Mock）；真实 Review 非流式 PASS | `answering/review.py`、`detection/llm.py` | `test_review_service.py`、`test_detection_review_answer.py`、`test_fast_response_v211.py` | V2 已补：confirmed/uncertain 且题型不同时回填 `question_type`，原始问题文本保留；V2.1.1 起正常技术问题不等待同步 LLM Review，低置信度后台复核不阻塞首段，已有输出后被拒绝时提升 `reviewing` 风险（不得标 safe） |
| RAG 自动检索注入（项目证据/通用知识分离） | TESTED | `rag/context.py`、`answering/rag.py`、`knowledge/*` | `test_rag.py`、`test_rag_runtime.py`、`test_answer_engine_v2.py` | V2 已补 Hybrid 检索（FTS5 + LIKE 召回 + 词覆盖/短语/BM25 重排）、去重、`score`/`confidence`、低相关过滤、`[简历]/[代码推断]` 来源前缀；**向量语义检索未做（本地无 embedding 服务）** |
| 个人知识模型（简历/项目/GitHub 证据 + 溯源 + 真实性约束） | TESTED | `knowledge/profile.py`、`resume/*`、`github/*` | `test_answer_engine_v2.py`、`test_answer_v2_eval.py` | 四层来源：RESUME / USER_CONFIRMED（手动编辑或 `/confirm`）/ CODE_INFERRED / TECHNICAL；迁移 v7 增加 `resume_projects.user_confirmed`；Prompt 强制真实性约束与不可信资料声明；GitHub 分析仍仅静态符号（未接 API） |
| 回答风格与操作（简短/详细/风格切换/重新生成） | TESTED | `detection/answer.py`、`answering/answer_runtime.py`、`app.py` | `test_answer_engine_v2.py`、`test_answer_api_v2.py` | 6 种预设：natural/concise/detailed/technical/plain/star；`regenerate` 支持切换风格并抢占旧任务；取消/状态/历史 API 已提供 |
| 回答质量检查（答非所问/编造经历/矛盾/过长/重复） | TESTED | `answering/quality.py` | `test_answer_engine_v2.py`、`test_answer_v2_eval.py` | 确定性检查：empty/too_long/repetition/off_topic/unsupported_personal_claim/unverified_metric；高风险在答案末尾追加提示（流式 delta 与 completed 一致）；可选 `LlmQualityReviewer`（默认未装配）；「与证据矛盾」「明显技术错误」仅由可选 LLM 复核覆盖 |
| 回答控制 API（状态/取消/重新生成/历史） | TESTED | `app.py` | `test_answer_api_v2.py` | `GET /api/answers`、`GET /api/answers/{id}`、`POST .../cancel`、`POST .../regenerate`；无运行时时 503；`GET /api/profile`、`POST /api/resume-projects/{id}/confirm` |
| 知识库 FTS5 | TESTED | `knowledge/store.py`、`ingest.py` | `test_knowledge.py`、`test_knowledge_api.py`、`test_answer_engine_v2.py` | V2 增加 `search_hybrid` 与 `delete_by_projects`（删简历级联清理知识块）；`/api/knowledge/search` 仍为 FTS 精确检索，RAG 使用 hybrid |
| 简历解析 PDF/DOCX + 项目提取 | TESTED | `resume/*` | `test_resume*.py`、`test_answer_api_v2.py` | 删除简历已级联清理上传文件（内容哈希命名）与项目知识块；无 LLM 抽取 |
| GitHub 仓库读取 / 候选匹配 / 关联存储 | TESTED | `github/client.py`、`store.py`、`analysis.py` | `test_github.py`、`test_github_analysis.py` | V2 已补 Core API：`POST /api/github/links`（DISCOVERED）、`GET /api/github/links`、`POST /api/github/analyze`；commit sha 固定 + 只读公开内容；真实 GitHub 网络调用未在本次环境验证（用 MockTransport 测试） |
| 代码分析（Tree 扫描/敏感排除/静态符号/证据报告） | TESTED | `codeintel/*`、`github/analysis.py`、`knowledge/ingest.py` | `test_codeintel.py`、`test_github_analysis.py` | V2 已接入知识库（旧仓库块先清理，避免旧提交残留/重复；新增 `repository_overview` 摘要块）；结果显式区分 facts / inferences / needsUserConfirmation；仅静态符号分析，无 LLM 语义分析 |
| 评测：CER/WER、检测标注集、延迟统计 | TESTED | `evaluation/*`、`evaluation/dataset` | `test_eval_*.py`、`test_answer_v2_eval.py`、`test_asr_v2.py` | V2 新增 `answer_v2.jsonl`（19 条，覆盖技术/项目/追问/缺证据/简历与 GitHub 不一致/混合/长问题/模糊/HR/行为/系统设计/算法/英文/代码）、`term_accuracy`（技术术语识别准确率）、`partial_stability`（Partial 稳定性）；真实会议语料评测仍 BLOCKED |
| SQLite 迁移 v1–v7 | TESTED | `storage/db.py` | `test_storage.py` | v7：`resume_projects.user_confirmed` |
| 日志脱敏 / 运行文件加固 | TESTED | `logging_setup.py`、`security.py` | `test_logging.py`、`test_security.py` | — |
| 用户数据导出与一键清空（数据治理） | TESTED | `app.py`（`GET /api/data/export`、`DELETE /api/data?confirm=true`） | `test_data_governance.py` | 导出简历/知识库/仓库/转写历史/个人资料，不含任何密钥；清空需显式确认且清理上传文件；保留 `settings` 与 schema 元数据。桌面 UI 入口未做；自动清理策略未做 |
| 端到端 Mock 集成（ASR final → 回答事件） | TESTED | `app.py`、`answering/*`、`knowledge/*` | `test_e2e_mock_pipeline.py` | 覆盖 ASR final → 转写落库 → 问题识别 → Review → 个人资料/RAG Prompt 注入 → Mock DeepSeek SSE → 协议事件 → 订阅端终态；真实 ASR/LLM BLOCKED |
| 性能基线与竞态（首 Token / 取消 / 抢占 / 回收） | TESTED（本地 FakeProvider） | `answering/answer_runtime.py`、`tests/test_performance_baseline.py` | `test_performance_baseline.py` | 本地基线：首 Token P50 15.0 ms / P95 16.0 ms、取消 P95 0.2 ms、旧答案覆盖 0 次、cleanup 回收生效；真实 LLM/ASR/Electron 延迟 BLOCKED（见 `docs/PERFORMANCE.md`） |
| Partial 提前草稿回答与生命周期（V2.1.1 + V2.1.2） | TESTED（Mock/FakeProvider）；真实 ASR 收益 BLOCKED | `answering/provisional.py`、`answering/answer_runtime.py`、`app.py` | `test_fast_response_v211.py`（V2.1.2 新增生命周期/并发/重试/确认/替换/撤销/场景 A–E） | V2.1.1 默认关闭（`RTC_PARTIAL_ANSWER`）；V2.1.2 每 Segment 生命周期状态 `not_started/running/completed/confirmed/replaced/cancelled/failed` + `started_once/attempt_count/max_retries/last_error/created_at/updated_at` + 每 Segment `asyncio.Lock` 并发保护；同 Segment 默认仅一次请求（20 条 Partial/并发 Partial 只产生 1 次调用），失败仅可重试错误且未超 `max_retries` 才受控重试；Final 一致复用（含已完成草稿）、实质差异撤销并重新生成、Final 否定撤销（含已完成草稿并发送 `answer.cancelled{draft:true}`）、Final 后迟到 Partial 不再建草稿；Session reset 清理状态/请求 |
| 端到端延迟追踪 T0–T7 与 provisional 指标（V2.1.2） | TESTED（Mock/FakeProvider）；真实延迟 BLOCKED | `evaluation/latency_trace.py`、`asr/vad.py`、`asr/manager.py`、`app.py`、`Overlay.vue`、`answer-latency.ts` | `test_fast_response_v211.py`、`answer-latency.test.ts`、`overlay-state.test.ts` | T0 优先 VAD 最后有效语音帧（缺失标 `estimated`）；T6 仅首个可读 `answer.delta`（`answer.started`/空 delta 不算）；T7 经 `nextTick`+`requestAnimationFrame` 且 DOM 可见后记录；同 request 仅一次 T5/T6/T7；样本 `draftState`（`draft_created/draft_confirmed/draft_replaced/draft_cancelled/normal_answer`）；指标含 provisional 创建/确认/替换/撤销/失败计数与比率（分母 `provisionalCreated`）、草稿首段显示 P50/P90/P95、Final 确认/替换耗时、`duplicateModelRequests`、`oldAnswerOverwrites`，按 Provider 分组且标注 environment/timebase；完整口径见 `docs/PERFORMANCE.md` 第 6 节 |
| 问题状态机与回答流程联动 | TESTED | `answering/answer_runtime.py` | `test_answer_runtime.py`、`test_performance_baseline.py` | 回答开始推进 `confirmed→answering`、完成 `answered`、取消 `cancelled`、失败/超时 `failed`、Review 拒绝 `ignored`；已被检测层标 `superseded` 的问题不强行改写 |
| 无活跃会话时的答案事件 sessionId | TESTED | `app.py` | `test_e2e_mock_pipeline.py`、`test_answer_runtime_app.py` | **已修复**：回退会话 id 由 `standalone` 改为符合协议模式 `^sess_[A-Za-z0-9_-]{8,64}$` 的 `sess_standalone`，避免无会话时答案事件协议校验失败 |

### 3.3 音频进程（services/audio-capture，C#）

| 功能 | 状态 | 实现位置 | 测试 | 备注 |
|---|---|---|---|---|
| WASAPI loopback / mic 采集、重采样、20ms 分帧 | TESTED + Level 3 真实长稳（30 分钟） | `src/Capture/WasapiCaptureSource.cs`、`src/Audio/*` | `tests/*`（111 passed）、`scripts/audio-soak.ps1`、`docs/reports/audio-soak-30m-loopback.json` | 60 分钟长稳 / 真实热插拔未执行；原有二进制帧协议未改 |
| 控制模式（capture.start/stop、audio.status） | TESTED + 真实 E2E | `src/Control/CaptureControl.cs` | `test_capture_*.py`、C# `ControlProtocolTests`、`scripts/e2e-audio-sources.ps1` | 支持进程级/回退/默认设备恢复/显式设备丢失；`_gate` 串行生命周期与 generation 隔离 |
| 设备/应用/腾讯会议发现（V2.2） | TESTED + Level 3 实机 | `src/Capture/AudioDiscovery*.cs`、`ProcessInspector.cs`、`AudioSessionCollector.cs`、`TencentMeetingDetector.cs`、`AudioDeviceWatcher.cs`、Core `audio/discovery.py` | `AudioDiscoveryTests`、`test_audio_discovery.py`、`scripts/e2e-audio-sources.ps1 -TestWeMeetDiscovery` | 真实设备/应用发现 PASS；真实 WeMeet 进程发现 `APP_FOUND`；**腾讯会议会议语音 Level 4 未执行** |
| 进程级 WASAPI Loopback（V2.2） | TESTED + Level 3 实机 | `WasapiCaptureSource.cs` 中 `ProcessLoopbackCaptureSource`、`CaptureControl.cs` | `ProcessLoopbackCaptureSourceTests`、真实 `--probe-process-audio`、`scripts/e2e-audio-sources.ps1` | 需 Windows 10 Build 20348+；tone-player 4s 199 帧/198 有声、隔离无关进程 149 帧/0 有声；目标退出自动回退系统回环 PASS |
| 音频来源管理 / 回退（V2.2） | TESTED + Level 3 实机 | Core `capture/source_manager.py`、`capture/controller.py`、`app.py`；Electron `shared/audio.ts`、`App.vue`、`main.ts`、`preload.ts` | `test_audio_source_manager.py`、`test_capture_source_manager.py`、`test_audio_api_v22.py`、`audio-helpers.test.ts`、`preload-whitelist.test.ts`、`e2e-audio-sources.ps1` | 五种策略、显式切换停旧启新、`fallbackHistory` 有界 20、旧 sidecar 退出；Electron 实机人工验收未逐项执行 |
| 模拟音频流 / 丢帧注入 | TESTED | `src/Protocol/*` | `FrameStreamerTests`、`CoreClientTests` | — |

### 3.4 桌面端（apps/desktop，Electron + Vue3）

| 功能 | 状态 | 实现位置 | 测试 | 备注 |
|---|---|---|---|---|
| Electron 主进程 / CSP / 自定义协议 / IPC 白名单 | TESTED | `src/main/main.ts`、`src/preload/preload.ts` | `tests/runtime-file.spec.ts`、`core-state.spec.ts` | — |
| Core 连接 / 心跳 / 状态归约 | TESTED（逻辑）；实机断网/重启 BLOCKED | `src/main/core-connection.ts`、`core-state.ts`、`status-poller.ts` | `core-state.spec.ts`、`status-poller.test.ts` | V2.1 已补轮询防重入与指数退避（1s→2s→4s→8s→15s 封顶，成功后恢复） |
| 答案事件 store / OverlayState（纯状态机） | TESTED（逻辑）；Electron 实机 BLOCKED | `src/renderer/services/answer-store.ts`、`overlay-state.ts`、`answer-latency.ts`、`Overlay.vue` | `answer-store.test.ts`、`overlay-state.test.ts`、`answer-latency.test.ts` | 已接入主进程事件转发与悬浮窗（PR #48/#53）；V2.1.2 已完成草稿保持 `draft`、Final 确认清除、撤销草稿 `revoked=true` 且清空正文、旧 generation 撤销只作用于对应 requestId 不误伤新问题；T6/T7 独立追踪模块（同 request 仅一次、隐藏不报、取消/失败/卸载清理、容量安全回收） |
| 简历管理页面 | TESTED（最小 UI） | `src/renderer/App.vue` | 无组件测试 | 上传/激活/删除/编辑项目 |
| GitHub / 代码分析 / 知识库 / 设置页面 | NOT_STARTED | 占位 | — | — |
| 桌面悬浮窗（四区布局、置顶、透明度、字号、内容保护、回答操作/历史/风格、草稿状态、T6/T7） | TESTED（逻辑）；Electron 实机 BLOCKED | `src/renderer/Overlay.vue`、`overlay-state.ts`、`answer-latency.ts`、`src/main/overlay-settings.ts`、`src/main/main.ts` | `overlay-state.test.ts`、`overlay-settings.test.ts`、`answer-latency.test.ts` | 无边框置顶 `showInactive` 不抢焦点；操作：采集/重新生成/简短/详细/取消/风格/历史；设置持久化到 `userData/overlay-settings.json`；V2.1.1 首段流式展示与草稿提示；V2.1.2 区分正式答案/草稿（识别中·待确认）/已撤销（不显示为有效答案），T6 仅首个可读 delta、T7 在 Vue 更新+渲染帧+DOM 可见后上报 |
| 全局快捷键（显隐/暂停/风格/重新生成/取消/简短/详细，可自定义） | TESTED（逻辑，已合并 PR #53）；实机冲突 BLOCKED | `src/main/shortcut-registry.ts`、`src/shared/overlay.ts` | `shortcut-registry.test.ts`、`overlay-settings.test.ts`（PR #53） | 默认 `Ctrl+Alt+O/P/X/R/S/[/]`；冲突记录并在界面提示；主窗口「设置」页可编辑保存 |
| 屏幕共享窗口保护 | IMPLEMENTED（`setContentProtection` 开关，已合并 PR #53）；兼容性 BLOCKED | `src/main/main.ts`、`src/renderer/App.vue` | 无自动化（依赖 Electron/OS） | Windows 使用 `SetWindowDisplayAffinity`，不同会议软件兼容性需实机逐个记录；不得宣称全部有效 |
| API Key 安全存储（safeStorage/DPAPI） | NOT_STARTED | — | — | 当前仅 Core 从环境变量读取 `DEEPSEEK_API_KEY`；设置页密钥管理未做 |

### 3.5 工程与 CI

| 功能 | 状态 | 备注 |
|---|---|---|
| GitHub Actions 四作业 CI（python / dotnet / node / windows-e2e） | TESTED | `.github/workflows/ci.yml`；协议生成一致性检查 `git diff --exit-code` |
| PR 合并记录 | 已合并 | #48（桌面答案事件+采集生命周期+Mock E2E）、#49（审计/状态文档/协议修复）、#50（回答引擎 V2）、#51（ASR 优化）、#52（GitHub 分析+知识库）、#54（性能基线/数据治理/端到端集成/验收清单）、#53（桌面悬浮窗）已按顺序合并到 `main`；合并后修复 `app.py` 中 `cancel_answer` 函数重名（旧 `/api/answers/cancel` 处理函数改名 `cancel_answer_legacy`，保留双接口兼容）。V2.1 PR #55–#62 已按顺序审查合并到 `main`（merge commit 保留历史，无强推）；V2.1.1 PR #63 已合并到 `main`（main 基线 `73c0c3a`）；**V2.1.2 PR 待审查，未合并**。#36 `feature/ri-6b-github-api` 已关闭（基于旧 main 已过期，能力由 #52 覆盖；分支保留） |

## 4. 真实环境验证情况（本次升级）

| 项目 | 状态 | 说明 |
|---|---|---|
| Python / C# / TS / Vue 自动化测试 | PASS | 见第 2 节 |
| 本地性能基线（FakeProvider：首 Token / 取消 / 抢占 / 回收） | PASS | `docs/PERFORMANCE.md`：首 Token P50 15.0 ms / P95 16.0 ms、取消 P95 0.2 ms、旧答案覆盖 0 次 |
| 真实 DeepSeek 首 Token / 完整回答延迟 | BLOCKED | 无 `DEEPSEEK_API_KEY`；本地 FakeProvider 基线不代表真实网络延迟 |
| 悬浮窗首屏 / UI 展示延迟、Electron 实机 | BLOCKED | 未在本次环境执行 GUI 实机计时 |
| 真实 DeepSeek API 流式问答 | BLOCKED | 当前环境未配置 `DEEPSEEK_API_KEY`，禁止提交密钥；Mock SSE 测试通过 |
| 真实 ASR（阿里云 / Deepgram） | BLOCKED | 未配置 Key；历史记录仅有 TTS 音频评测，非真人会议 |
| 真人双讲 / 真实面试录音评测 | BLOCKED | 需要用户提供匿名化真实语料；不得上传真实面试录音到第三方 |
| 30 分钟真实音频采集（V2.2 系统回环） | PASS（Level 3，真实 WASAPI 静音流） | `scripts/audio-soak.ps1` + `docs/reports/audio-soak-30m-loopback.json`；60 分钟未执行；真实设备热插拔 / Core 重启 / 断网恢复仍 BLOCKED（需人工操作） |
| 腾讯会议会议语音采集（Level 4） | BLOCKED（NOT_RUN） | 需人工登录腾讯会议进入真实会议并播放测试语音；已真实验证仅到进程发现 `APP_FOUND`（Level 3 部分），**不得宣称腾讯会议自动采集完成** |
| 腾讯会议桌面客户端进程发现（Level 3 部分） | PASS | `scripts/e2e-audio-sources.ps1 -TestWeMeetDiscovery`：真实启动 WeMeet → `APP_FOUND`、进程信息、`sessionFound=false`；关闭后释放 |
| 屏幕共享隐藏 / 内容保护兼容性（腾讯会议、微信 PC 等） | BLOCKED | 需要安装对应会议软件并实机验证 |
| 桌面 Electron 实机启动 / 安装包 | BLOCKED | 未在本次环境执行打包与 GUI 实机操作 |
| 真实面试端到端延迟（T0–T7，真实 DeepSeek + 真实 ASR + Electron 实机） | BLOCKED | V2.1.2 计时口径与 Mock 测试已完成；真实延迟需配置 Key 与实机采集后回填 `docs/PERFORMANCE.md` |
| 真实环境草稿撤销 UI 与 T7 可见性 | BLOCKED | 纯逻辑测试通过；需 Electron 实机确认窗口隐藏/最小化/多显示器场景 |

## 5. 已知未完成事项（V2.0 待办）

1. ~~回答引擎 V2：问题细分类、个人资料模型与证据溯源、追问上下文继承、回答风格与重新生成、质量检查与真实性约束~~（阶段二已交付并 TESTED；真实 LLM 效果仍 BLOCKED）。
2. ~~双来源问题检测策略：默认仅 loopback（面试官）触发回答~~（阶段三已交付）。
3. ASR 术语表/重试/延迟统计/Partial 稳定性与术语准确率已交付；剩余：ASR 成本（token/计费）统计、真实会议录音评测与 30 分钟稳定性（BLOCKED）。
4. ~~RAG：Hybrid 检索、去重、置信度、过滤低相关结果~~（已交付）；向量语义检索未做。
5. ~~GitHub 分析 API 与知识库写入（代码事实 / 模型推断 / 待用户确认分离）~~（阶段四已交付并 TESTED；真实 GitHub 网络调用与 LLM 语义分析未做）。
6. ~~桌面悬浮窗与快捷键、隐私保护~~（阶段五 PR #53：四区布局/置顶/透明度/字号/内容保护开关/自定义快捷键/设置页，逻辑已 TESTED；Electron 实机与屏幕共享兼容性 BLOCKED）；API Key 安全存储（safeStorage/DPAPI）仍 NOT_STARTED。
7. ~~性能基准与安全数据治理~~（阶段六：本地性能基线与报告 `docs/PERFORMANCE.md`、`GET /api/data/export`、`DELETE /api/data?confirm=true` 已 TESTED）；剩余：真实延迟基准（BLOCKED）、数据自动清理策略、桌面端导出/清空入口、ASR 成本统计。
8. 真实环境验收清单（`docs/ACCEPTANCE_V2.md` 17 项）执行：需 Key 与 Windows 实机条件，当前 BLOCKED。
9. 桌面主窗口 GitHub / 代码分析 / 知识库页面仍为占位；Electron 打包发布（P10）未开始。

## 6. V2.1 / V2.1.1 专项状态（已合并到 main）

> V2.1 PR #55–#62 已按 PR1→PR8 顺序审查并合并到 `main`；V2.1.1（1 秒极速响应专项）PR #63 已合并到 `main`（基线 `73c0c3a`）；V2.1.2 PR #64 已合并到 `main`（merge commit `6dfa8c9`）。
> V2.1.2 验证结果见第 6.4 节；V2.1.2 基线：Python 720 passed / 3 skipped，桌面 68 passed，协议 35 passed，C# 91 passed。
> V2.2 将基线更新为：Python **755 passed / 3 skipped**、桌面 **112 passed**、协议 **42 passed**、C# 91 passed（见第 2 节与第 7 节）。

### 6.1 V2.1 功能状态

| 功能 | 状态 | 实现位置 | 测试 / 证据 | 备注 |
|---|---|---|---|---|
| 悬浮窗历史 Map/generations 内存清理 | TESTED | `apps/desktop/src/renderer/services/overlay-state.ts` | `overlay-state.test.ts`（100/1000/10000、当前项保护、reset） | 修复先截断后清理导致永不释放 |
| AnswerRuntime 有界统计/会话回收/句柄回收/去重 | TESTED | `answering/answer_runtime.py` | `test_runtime_governance.py`、`test_realtime_v21.py`、`test_stress_v21.py` | 修复 `_handles` 残留与 cleanup 误删映射 |
| 证据等级门禁 A/B/C/D/NONE + 流式风险状态 + 结构化质量评分 | TESTED（真实 LLM BLOCKED） | `answering/truthfulness.py`、`quality.py`、`answer_runtime.py`、`detection/answer.py`、协议 `AnswerRisk` | `test_truthfulness_v2.py`、`evaluation/dataset/truthfulness_v2.jsonl`、`overlay-state.test.ts` | 流式 started 固定 `reviewing`；`technicalRisk=0` 附 `technical_not_checked` 警告；确定性启发式不等价语义核查 |
| ASR 术语表/数字规范化/final 去重/partial 稳定性/Provider 对比框架 | TESTED（真实 Provider/真人语料 BLOCKED） | `asr/glossary.py`、`asr/numbers.py`、`asr/manager.py`、`evaluation/metrics.py` | `test_asr_v21.py` | 数字规范化保留原文与修订原因；版本号/惯用语保护 |
| 实时链路延迟分解/过期片段/自适应 VAD/partial 预览/重复问题去重 | TESTED（真实音频 BLOCKED） | `asr/vad.py`、`asr/manager.py`、`detection/engine.py`、`answering/answer_runtime.py` | `test_realtime_v21.py`、`test_fast_response_v211.py` | V2.1 初始默认关闭；V2.1.1 起 `AudioHub` 默认 `RTC_VAD_END_SILENCE_MS=300`、`RTC_VAD_ADAPTIVE_END_SILENCE` 默认开启（可环境变量覆盖）；持续流式 Provider 未接入；真实语音最佳参数 BLOCKED |
| 桌面轮询防重入/退避/多显示器窗口恢复/快捷键生命周期 | TESTED（Electron/多屏/共享实机 BLOCKED） | `status-poller.ts`、`window-bounds.ts`、`Overlay.vue`、`App.vue`、`main.ts` | `status-poller.test.ts`、`window-bounds.test.ts` | 复用既有 `CoreConnection` 重连状态机 |
| 长时间运行压力测试与资源采样 | TESTED（模拟 Provider 30 分钟 passed）；实机 BLOCKED | `copilot_core/stress.py`、`scripts/stress_runtime.py` | `test_stress_v21.py`、`docs/reports/stress-30m.json` | 30 分钟：3600 问题/10000 状态更新，RSS 55.5→49.2 MB（峰值 55.9），任务/会话/统计有界，无残留句柄；不代表真实 Electron/C#/Provider |
| RAG 评测集/指标与 Hybrid 检索优化 | TESTED（真实用户语料 BLOCKED） | `evaluation/rag.py`、`knowledge/text.py`、`knowledge/store.py`、`rag/context.py` | `test_rag_v21.py`、`evaluation/reports/rag-v2.json` | Recall@6 0.95 / MRR 1.0 / 错误证据率 0.3043 / 无证据识别率 1.0 |
| Prompt Injection 不可信输入隔离 | TESTED（真实模型抵抗力 BLOCKED） | `detection/answer.py` | `test_security_v21.py` | 标签转义 + 包裹 + 系统规则 |
| 用户资料删除生命周期与一键清空内存状态 | TESTED | `app.py`、`resume/store.py`、`github/store.py`、`detection/*`、`answering/answer_runtime.py` | `test_security_v21.py`、`test_data_governance.py` | 删除简历级联清理孤儿仓库/快照/报告/知识块；清空含内存状态与 stale active_resume_id |
| API Key 安全存储（safeStorage/DPAPI） | NOT_STARTED / BLOCKED | — | — | 当前仅环境变量读取、不落盘、不入日志；实机凭据存储未做 |
| 真实 Windows 验收（V2.1 追加项 18–27） | BLOCKED | `docs/ACCEPTANCE_V2.md` | — | 真实 Key、真人语料、Electron 实机、多显示器/DPI、屏幕共享、设备热插拔、30/60/120 分钟真实采集 |

### 6.2 V2.1 / V2.1.1 PR 状态

- V2.1 分阶段 PR #55–#62（PR1 缺陷复核与内存治理 → PR2 AI 回答真实性 → PR3 ASR 精度 → PR4 实时链路 → PR5 Electron 稳定性 → PR6 长时运行压力测试 → PR7 RAG 评测 → PR8 数据安全/文档/验收）已按顺序审查合并到 `main`（merge commit 保留历史，无强推）。
- V2.1.1 PR #63（取消 Review 前置等待、极速首段、Partial 提前草稿默认关闭、VAD 可配置、RAG 提速、悬浮窗首段、T0–T7 埋点）已合并到 `main`；合并后验证：pytest 703 passed/3 skipped、ruff 通过、桌面 53 passed、协议 35 passed、C# 91 passed、CI 四项检查通过。
- V2.1.2 PR #64 已合并到 `main`（merge commit `6dfa8c9`），main CI 4/4 通过；不发布安装包。

### 6.3 V2.1 文档统一说明
- `README.md`、`IMPLEMENTATION_PLAN.md`、`TEST_PLAN.md`、`SECURITY.md`、`docs/PROJECT_STATUS.md`、`docs/AUDIT_V2.md`、`docs/PERFORMANCE.md`、`docs/ACCEPTANCE_V2.md` 已同步 V2.1/V2.1.1/V2.1.2；修正 `SECURITY.md` 中“API Key 由 safeStorage 持有”的不实描述（实际为环境变量，safeStorage NOT_STARTED）。
- 所有测试数、状态与源码路径对应；模拟 Provider/合成语音结果均明确标注，不写作真实环境验证。

### 6.4 V2.1.2 合并后质量治理（分支待审查，未合并）

| 修复项 | 状态 | 修改文件 | 测试证据 | 说明 |
|---|---|---|---|---|
| 同 Segment Provisional 重复模型请求 | TESTED（Mock/FakeProvider） | `answering/provisional.py`、`answering/answer_runtime.py` | `test_fast_response_v211.py`：20 条相同 Partial 仅 1 次请求、完成后继续 Partial 不再请求、并发 Partial 仅 1 请求、不同 Segment 独立 | 生命周期状态 `not_started/running/completed/confirmed/replaced/cancelled/failed`；`started_once/attempt_count/max_retries/last_error/created_at/updated_at`；每 Segment `asyncio.Lock`；Runtime 侧 provisional 同会话同 Segment 幂等；失败仅在可重试错误且未超 `max_retries` 时重试；Session reset 清空状态/请求 |
| Final 确认/替换/撤销（含已完成草稿） | TESTED（Mock）；Electron 实机 BLOCKED | `provisional.py`、`answer_runtime.py`、`app.py`、协议 `events.v1.json` + 生成产物、`overlay-state.ts`、`Overlay.vue` | `test_fast_response_v211.py`（completed 草稿撤销/确认/替换、Final 先到、迟到 Partial）、`overlay-state.test.ts`（撤销/旧 generation 隔离） | `confirm_provisional` 支持 RUNNING/COMPLETED；`revoke_provisional` 撤销已完成草稿并发送 `answer.cancelled{draft:true}`（reason `review_rejected`/`superseded`）；历史清空正文并 `revoked=true`；Overlay 对草稿撤销显示“已撤销”且不显示为有效答案；旧撤销事件按 requestId 隔离不误伤新问题 |
| provisional 延迟统计与指标 | TESTED（Mock/FakeProvider） | `evaluation/latency_trace.py`、`app.py` | `test_fast_response_v211.py`（确认/替换/撤销/失败/重复请求/T6-T7 幂等） | 样本 `draftState`：`draft_created/draft_confirmed/draft_replaced/draft_cancelled/normal_answer`；指标：provisional 创建/确认/替换/撤销/失败计数与比率（分母 `provisionalCreated`）、草稿首段显示 P50/P90/P95、Final 确认/替换耗时、重复模型请求计数；已确认草稿进入正式首段显示统计，未确认/被替换/被撤销不混入正式成功率；按 Provider 分组并标注 `environment`/`timebase`；规范见 `docs/PERFORMANCE.md` 第 6 节 |
| T6 首个有效 delta / T7 实际可见显示 | TESTED（纯逻辑 + 类型检查）；Electron 实机 BLOCKED | `Overlay.vue`、`answer-latency.ts`（新增）、`overlay-state.ts` | `answer-latency.test.ts`（10 用例）、`overlay-state.test.ts` | T6 仅在首个非空（非纯空白）`answer.delta` 回调中记录，`answer.started`/空 delta 不记录；T7 在 `sync()` → Vue `nextTick()` → `requestAnimationFrame()` → 确认 `.answer-text` 内容匹配、窗口可见、尺寸/样式可见后记录；隐藏/取消/失败/卸载不上报；同 request 仅一次；Map 容量安全回收 |
| T0 真实最后有效语音帧 | TESTED（Mock/单元）；真实音频 BLOCKED | `evaluation/latency_trace.py`、`asr/vad.py`、`asr/manager.py` | `test_fast_response_v211.py`（VAD 时间戳、AsrManager 真实 T0、缺失标记 `estimated`） | `SpeechSegment` 增加 `last_speech_end_ts_ns`/`vad_end_ts_ns`；`_resolve_last_speech_monotonic` 仅在同一采集时间轴上做差再回推 monotonic T1；缺失时回退估算并标记 `t0Source="estimated"`；不改变 VAD 切分行为 |
| 文档状态统一 | TESTED | `README.md`、`docs/PROJECT_STATUS.md`、`docs/PERFORMANCE.md`、`docs/ACCEPTANCE_V2.md`、`docs/DELIVERY_V2_1.md` | 文档审查 | 清理 PR #48/V2.1 未合并/悬浮窗未接等过期描述；统一 `IMPLEMENTED/TESTED/VERIFIED/BLOCKED`；真实 DeepSeek/ASR/真人语音/Electron 实机均保持 BLOCKED |
| 自动化回归场景 A–E | TESTED（Mock/FakeProvider） | `test_fast_response_v211.py` | A 正常复用、B 否定撤销、C 实质变化替换、D 连续追问隔离、E 1000 Segment 有界 | 1000 Segment 后 controller states ≤16、closed ≤64、tracker samples ≤50、runtime trackedTasks/handles 有界、重复请求 0、旧答案覆盖 0 |
| Windows E2E 复测（V2.1.2） | TESTED（本机 Windows） | `scripts/e2e-smoke.ps1`、`scripts/e2e-control.ps1` | `e2e-smoke.ps1 -Seconds 3` PASS；`e2e-control.ps1` PASS（282 帧、peak -10.5 dBFS、idle、无残留） | `e2e-audio.ps1` 60s 本轮未重跑（历史基线 PASS）；真实面试音频采集仍 BLOCKED |
| 真实环境验收（真实 DeepSeek / ASR / 真人语音 / Electron 实机延迟与撤销 UI） | BLOCKED | — | — | 本机未配置真实 Key，未在 Electron 实机执行；不得将 Mock 数据写作真实面试成绩 |

## 7. V2.2 截图问答与双模式（PR #65–#70，已合并到 main `95b8f45`）

> 基线：`feature/v2.2-phase1-screenshot` → `phase2` → `phase3` → `phase4` → `phase5` → `phase6` 顺序拆分，PR1–PR6 已按顺序合并到 `main`（merge commit，无强推）；未发布安装包。协议新增 7 个 `screenshot.*` 事件并重新生成 TS/Python 模型；现有语音 `AnswerRuntime` 未重写。V2.2 音频专项（PR #71–#74）见 7.4 节。

### 7.1 能力状态

| 功能 | 状态 | 实现位置 | 测试 / 证据 | 备注 / 真实环境 |
|---|---|---|---|---|
| 全局截图快捷键 `Ctrl+Shift+Q`（可自定义/冲突检测/重新注册/退出注销） | TESTED（逻辑）；实机 BLOCKED | `apps/desktop/src/main/shortcut-registry.ts`、`overlay-settings.ts`、`main.ts` | `shortcut-registry.test.ts`、`overlay-settings.test.ts` | 不影响原有快捷键；Electron 实机与会议软件冲突需人工验收 |
| 三种截图方式：全屏 / 当前显示器 / 手动框选 | TESTED（逻辑）；实机 BLOCKED | `apps/desktop/src/main/screenshot-capture.ts`、`main.ts`、`renderer/region.ts`、`region.html` | `screenshot-capture.test.ts`（14 用例） | 支持多显示器坐标转换、DPI/缩放、取消、超时、尺寸/文件大小与数量限制；实机多屏/缩放 BLOCKED |
| 截图任务状态机 `idle→capturing→preprocessing→recognizing→answering→completed` 与异常态 | TESTED（注入） | `services/copilot-core/src/copilot_core/screenshot/runtime.py` | `test_screenshot_runtime_v22.py`（20 用例） | 独立 requestId 幂等、不覆盖旧任务、并发上限（默认 3）、单任务取消、超时、可重试识别错误受控重试（默认 1 次）、有界任务表（默认 50） |
| 统一图片理解接口与结构化输出（12 必需字段 + source/uncertain/timings） | TESTED（FakeProvider） | `screenshot/models.py`、`ocr.py`、`vision.py`、`recognizer.py`、`factory.py` | `test_screenshot_ocr_v22.py`、`test_screenshot_vision_v22.py`、`test_screenshot_recognizer_v22.py` | 本地 OCR 优先；OCR 缺失/低置信/缺少结构时在 Vision 显式启用后补充；Vision 超时/失败时若 OCR 有内容则降级并标 uncertain/警告；不编造约束 |
| 本地 OCR（RapidOCR 优先）与配置 | TESTED（FakeEngine）；真实 OCR BLOCKED | `screenshot/ocr.py`、`factory.py` | `test_screenshot_ocr_v22.py`、`test_screenshot_recognizer_v22.py` | 当前开发环境未安装 `rapidocr_onnxruntime`/`rapidocr` 时返回 `ocr_not_configured`；未在真实截图上评测中英文/公式/表格精度 |
| 可替换 Vision Provider（OpenAI 兼容图像理解接口）与隐私 | TESTED（MockTransport/FakeVision）；真实 API BLOCKED | `screenshot/vision.py`、`factory.py` | `test_screenshot_vision_v22.py` | 默认关闭，仅 env 注入 Key；baseUrl 脱敏；多图 data URL；超时/401/403/402/404/429/5xx 映射；不假设 DeepSeek 多模态 |
| 编程题专项回答（六段式、8 语言、复杂度、测试用例、追问/重新生成） | TESTED（FakeStream）；真实 DeepSeek BLOCKED | `screenshot/programming.py` | `test_screenshot_programming_v22.py`（11 用例）、`test_screenshot_e2e_v22.py` | 支持 Python/Java/C++/JavaScript/TypeScript/Go/C#/SQL；题目指定语言优先于 `RTC_SCREENSHOT_LANGUAGE_PREFERENCE`；防 Prompt Injection；有界上下文（主回答 12000 字符、最近 6 条追问） |
| 语音/截图双模式任务隔离与共享服务 | TESTED（注入 Provider） | `answering/answer_runtime.py`（未重写）、`screenshot/runtime.py`、`screenshot/latency.py` | `test_screenshot_runtime_v22.py` 交叉取消/并发用例、`test_screenshot_e2e_v22.py` | 两套 requestId/状态/取消独立；事件分别为 `answer.*` 与 `screenshot.*`；共享简历/知识库/RAG 但不互相污染；`/api/latency/metrics` 分项记录 `screenshot.runtime` 与 `screenshot.latency` |
| 协议事件与 fixtures | TESTED | `packages/protocol/schema/events.v1.json`、`src/index.ts`、`python/copilot_protocol/envelope.py`、生成产物、`fixtures/screenshot.*.json` | `protocol.spec.ts`、`test_protocol.py`（协议 42 passed） | `screenshot.started/state/recognition/delta/completed/cancelled/failed`；Schema 唯一事实源；非 answer 事件的 required 信封字段保持兼容，运行时事件携带 `requestId` |
| Core 截图 API | TESTED（TestClient + 注入运行时） | `app.py` | `test_screenshot_api_v22.py`（11 用例） | `GET /api/screenshot/config`、`POST /api/screenshot/analyze`、`GET/DELETE /api/screenshot/history`、`POST /api/screenshot/{id}/cancel|follow-up|regenerate`、`GET /api/screenshot/{id}`、`POST /api/screenshot/latency/client`；全部要求 `X-Copilot-Token`；`/api/data/export` 增加 `screenshotHistory`，删除数据同时清理运行时/延迟样本 |
| 桌面事件门控与桥接 | TESTED（纯逻辑/IPC 白名单） | `main/screenshot-events.ts`、`core-connection.ts`、`main.ts`、`preload/preload.ts`、`shared/bridge.ts`、`shared/ipc.ts` | `screenshot-events.test.ts`、`preload-whitelist.test.ts` | 有界 64 请求门控拒绝重复/乱序 delta 与终态后事件；独立 `copilot:screenshot-event` 转发；固定 IPC 通道白名单、无通用 send/invoke |
| 悬浮窗双模式 UI/UX 升级 | TESTED（格式化/状态/构建）；Electron 实机 BLOCKED | `renderer/Overlay.vue`、`renderer/overlay.css`、`renderer/services/screenshot-state.ts`、`screenshot-format.ts` | `screenshot-format.test.ts`（8 用例）、`screenshot-state.test.ts`（8 用例）、桌面 112 passed | 基于既有 Overlay.vue；双模式入口、顶部状态/取消、中部识别结果与六段回答、底部追问/重新分析/重新生成/详细简洁/保存/清除/历史/清空历史；代码高亮、复制、长代码滚动；复用多显示器窗口恢复与字号设置 |
| 性能 T0–T7（截图链路）与有界资源 | TESTED（FakeProvider 时钟注入）；真实延迟 BLOCKED | `screenshot/latency.py`、`runtime.py`、`Overlay.vue` | `test_screenshot_runtime_v22.py`、`test_screenshot_api_v22.py`、`test_screenshot_e2e_v22.py` | 记录 T0 触发、T1 采集完成、T2 预处理完成、T3 首次识别、T4 结构化问题、T5 模型首有效片段、T6 首段显示（桌面 rAF 后上报）、T7 完整答案；样本有界 200，仅存耗时/状态/provider/model，不含图片/题目/回答/密钥 |
| 隐私与存储治理 | TESTED（逻辑）；实机 BLOCKED | `main.ts`、`screenshot-capture.ts`、`models.py`、`vision.py`、`runtime.py` | `screenshot-capture.test.ts`、`preload-whitelist.test.ts`、`test_screenshot_vision_v22.py`、`test_screenshot_api_v22.py` | 截图默认临时目录 `%TEMP%\realtime-copilot\screenshots`；启动与每小时清理过期临时截图；主动保存系统对话框；清除当前/清空历史清理 Core 历史、内存图片副本与临时文件；内存图片副本有界 8；Vision 远程上传默认关闭且需显式配置；`ScreenshotImage.data` 不参与 repr；日志/错误不暴露图片原始内容或 Key |
| 端到端场景 A–H | TESTED（A–G 注入 Provider；H 为 150 轮加速长稳） | `test_screenshot_e2e_v22.py`、`test_screenshot_runtime_v22.py`、桌面格式化测试 | 6 个 E2E 用例 + 交叉取消/并发/长代码测试 | A 截图→OCR→回答；B OCR 失败→Vision 补充；C Vision 超时→降级为 uncertain OCR；D 连续快速截图互不覆盖（超并发返回 busy）；E 语音与截图并发完成；F 取消截图不影响语音（及反向）；G 长代码流式分片/解析/高亮；H 加速长稳任务表与延迟样本有界、无残留活动任务。**真实 30 分钟截图长稳未执行** |

### 7.2 V2.2 真实环境未验证项（BLOCKED / 未执行）

| 项目 | 状态 | 原因 / 需用户提供 |
|---|---|---|
| 真实 RapidOCR 截图中英文/代码/公式/表格识别精度 | BLOCKED | 需安装 `rapidocr_onnxruntime`（或 `rapidocr`）与真实截图样本；当前仅 FakeEngine 编排测试 |
| 真实 Vision 兼容图像理解服务（复杂题图/架构图/流程图） | BLOCKED | 需用户提供兼容 OpenAI Chat Completions 图像输入的服务地址、模型名与 API Key（仅通过环境变量注入） |
| 真实 DeepSeek 编程题流式问答质量与延迟 | BLOCKED | 需 `DEEPSEEK_API_KEY` 与网络；当前仅注入流式文本测试提示词构造、六段解析、错误处理与指标 |
| Windows Electron 实机截图、多显示器/DPI、框选、快捷键冲突、剪贴板、滚动与保存对话框 | BLOCKED | 需 Windows 图形会话实机执行；当前自动化覆盖逻辑、状态机、IPC 白名单与构建 |
| 30 分钟真实截图问答长稳（真实 OCR/Vision/DeepSeek） | 未执行（NOT_RUN） | 仅完成 150 轮加速有界测试；真实 30 分钟需配置 Key 与实机按 `docs/ACCEPTANCE_V2.md` V2.2 步骤单独执行并记录，不得写成 PASS |
| 屏幕共享保护兼容性 | BLOCKED | `setContentProtection` 仅作为合规隐私能力，不保证不可检测；需在目标会议软件实机验证 |

### 7.3 V2.2 本地配置与截图数据规则

- 环境变量：`RTC_OCR_PROVIDER`（默认 `rapidocr`，`none/off/disabled` 关闭）、`RTC_SCREENSHOT_LANGUAGE_PREFERENCE`、`RTC_SCREENSHOT_STYLE`（`detailed`/`concise`）、`RTC_SCREENSHOT_MAX_CONCURRENT`（3）、`RTC_SCREENSHOT_MAX_TASKS`（50）、`RTC_SCREENSHOT_TIMEOUT_SECONDS`（120）、`RTC_SCREENSHOT_MAX_RETRIES`（1）、`RTC_VISION_ENABLED`（默认 `false`）、`RTC_VISION_BASE_URL`、`RTC_VISION_MODEL`（默认 `gpt-4o-mini`）、`RTC_VISION_PROVIDER`（默认 `openai_compatible`）、`RTC_VISION_API_KEY`（或 `RTC_VISION_API_KEY_ENV` 指定变量名）、`RTC_VISION_TIMEOUT_SECONDS`、`RTC_VISION_MAX_IMAGES`、`DEEPSEEK_API_KEY`。
- API Key 仅环境变量读取，不写入源码、SQLite、日志或 GitHub；`GET /api/screenshot/config` 仅返回 `apiKeyConfigured` 等布尔信息，Vision base URL 脱敏；`/api/data/export` 不含密钥。
- 截图数据：默认临时目录 `%TEMP%\realtime-copilot\screenshots`（权限由本地用户目录保障）；启动清理与每小时清理超过 `SCREENSHOT_TEMP_MAX_AGE_MS` 的临时文件；UI「保存截图」由系统对话框主动导出；「清除当前截图」取消活动任务并释放该任务内存副本；「清空历史」调用 `DELETE /api/screenshot/history` 并清空内存副本（≤8）与所有临时截图；退出时取消跟踪任务并释放内存副本。Core 不持久化截图原始字节与 base64；延迟样本不保存图片、题目、回答内容。
- 不实现绕过监考、规避会议方检测或隐瞒被禁止 AI 使用的功能；`setContentProtection` 不宣传为绝对不可检测。
- Windows 实机验收步骤（V2.2 追加）：1) 配置 `DEEPSEEK_API_KEY`，可选安装 RapidOCR 并配置 `RTC_VISION_*`；2) 启动 Core 与桌面端，确认 `Ctrl+Shift+Q` 触发框选、全屏、当前显示器三种截图并有即时反馈；3) 在多显示器不同缩放比例下验证坐标正确；4) 截图中文/英文/代码/公式/表格，核对识别结果与不确定提示；5) 验证编程题输出六段内容与 8 种语言，测试复制代码、长代码滚动、简洁/详细切换、追问、重新分析、重新生成、历史与清除；6) 截图问答进行时发起语音问答并交叉取消，确认互不覆盖；7) 检查 `%TEMP%\realtime-copilot\screenshots` 清理、保存对话框、日志不含图片/Key、`GET /api/screenshot/config` 不返回 Key；8) 记录 `GET /api/latency/metrics` 中 `screenshot` 数据并单独注明真实环境 `RTC_LATENCY_ENV`，连续运行 30 分钟观察内存/任务残留。

### 7.4 V2.2 音频采集专项（PR #71–#74，分支依赖栈待审查未合并）

> 详细审计、架构、Windows 兼容性、故障排查与人工验收步骤见 [AUDIO_CAPTURE_V22.md](AUDIO_CAPTURE_V22.md)。基线 `main` = `95b8f45`；PR 依赖顺序 #71 → #72 → #73 → #74；未自动合并 PR、未发布安装包。

| 功能 | 状态 | 实现位置 | 测试 / 真实环境证据 | 备注 / 未完成 |
|---|---|---|---|---|
| Preload sandbox 安全白名单 | TESTED（单测/类型检查/构建）；Electron 实机 BLOCKED | `apps/desktop/src/preload/preload.ts`（内联通道白名单，type-only import `shared/ipc`） | `preload-whitelist.test.ts`（sandbox 安全、双向一致、主进程 handler 校验，含 5 个音频通道）；真实 Electron 截图快捷键/框选历史 PASS | 修复 sandbox 模式下 `require('../shared/ipc')` 导致 `window.copilot` 不可用；后续 PR 依赖此项 |
| Windows 设备/应用/腾讯会议发现 | TESTED + Level 3 实机 | C# `AudioDiscovery*.cs`、`ProcessInspector.cs`、`AudioSessionCollector.cs`、`TencentMeetingDetector.cs`、`AudioDeviceWatcher.cs`；Core `audio/discovery.py` | `AudioDiscoveryTests`（12）、`test_audio_discovery.py`、真实 `--scan-audio`（build 26300，约 260ms，返回多端点/应用会话/`processLoopback.supported=true`）、真实 WeMeet 启动 `APP_FOUND` | 设备模型：`deviceId/deviceName/deviceType/direction/state/isDefault/isAvailable/supportedFormats/lastSeenAt`；腾讯状态 `NOT_FOUND/APP_FOUND/SESSION_FOUND/AUDIO_ACTIVE/CAPTURE_AVAILABLE/CAPTURING/DATA_RECEIVED/FAILED`；浏览器仅 `browser_level` |
| 进程级 WASAPI Loopback（进程树包含/排除） | TESTED + Level 3 实机 | `ProcessLoopbackCaptureSource`（NAudio `WithProcessLoopback` + `BuildAsync`）、`ProcessLoopbackProbe`、`CaptureOptions`、`Program.cs` | `ProcessLoopbackCaptureSourceTests`、真实 `--probe-process-audio`（tone-player 4s：199 帧/198 有声，peak ≈ -10.45 dBFS；采集无关进程 3s：149 帧/0 有声）、E2E 手动应用进程级采集可听帧 PASS | 要求 Windows 10 Build 20348+；不支持时明确 `windows_build_too_old` 并回退/报错；低于 20348 实机 NOT_RUN |
| 音频来源管理与策略 | TESTED + Level 3 实机 | Core `capture/source_manager.py`、`controller.py`、`app.py`；Electron `shared/audio.ts`、`shared/ipc.ts`、`bridge.ts`、`preload.ts`、`main.ts`、`App.vue`、`styles.css` | `test_audio_source_manager.py`、`test_capture_source_manager.py`、`test_audio_api_v22.py`、`audio-helpers.test.ts`、`preload-whitelist.test.ts`、`pnpm typecheck/build`、真实 `e2e-audio-sources.ps1` | 策略 `auto/loopback_only/prefer_tencent_meeting/manual_app/manual_device`；`/api/audio/sources|scan|select|status|switch`（token 保护）；`select` 不重启；`switch` 先停旧再启新；并发 start 仅 1 个 sidecar；旧 sidecar 退出、generation 递增；UI 显示来源/模式/音量/最近音频时间/错误/回退/诊断/隐私范围 |
| 自动回退 | TESTED + Level 3 实机 | `CaptureControl.cs`（启动失败/运行中失败回退，`mic_unavailable` 不回退，回退失败上报 `fallback_failed`）、Core `controller.py`/`source_manager.py`（补 `targetSourceId`、`fallbackHistory` 有界 20 去重） | 真实 E2E：结束进程级目标后自动回退系统回环并收到新可听帧（`fallback.used=true, process->loopback`，`fallbackHistory` 记录）；单测 `prefer_tencent`/`manual_app` 回退与禁用回退报错 | `starting` 不标记 CAPTURING；`dataReceived` 必须真实收到帧 |
| 协议向后兼容扩展 | TESTED | `packages/protocol/schema/events.v1.json`、生成 TS/Python、`envelope.py`、fixtures `audio.status.process-fallback.json` / `capture.start.process.json` | 协议 **44 passed**（fixtures 覆盖全部事件、场景 fixtures 往返校验）；C# `AudioStatusReport` 旧字段省略测试 | 未新增独立 `audio.*` 事件类型/未升版本：元数据挂 `audio.status` 可选 `captureSource`/`fallback`，发现与切换走 HTTP API；旧客户端忽略未知字段 |
| 30 分钟真实系统回环长稳 | PASS（Level 3） | `scripts/audio-soak.ps1`、`docs/reports/audio-soak-30m-loopback.json` | 真实 Core + 真实 sidecar + 静音 tone-player 真实 WASAPI 流（`simulated=false`）：1801.0 s / 90018 帧 / gaps=duplicates=invalid=tooLarge=rateLimited=timestampRegressions=dropped=interruptions=0；Core 内存 77.36→39.0 MB（峰值 77.69 MB）、sidecar 64.3→61.96 MB（峰值 69.41 MB）；CPU Core 20.17 s / sidecar 25.55 s；停止后 idle 且 sidecar 退出 | 60 分钟长稳 **NOT_RUN**；进程级 30/60 分钟长稳未单独运行 |
| 腾讯会议真实会议语音（Level 4） | **BLOCKED / NOT_RUN** | — | 未执行：无法在自动化环境登录腾讯会议并加入真实会议 | 进程发现成功 ≠ 音频采集成功；必须在真实会议中验证腾讯会议进程级采集、耳机/扬声器切换、退出/重启、异常会话；完成前不得标记正式完成 |
| 真实设备热插拔（耳机/蓝牙/默认设备切换） | NOT_RUN（逻辑已实现 + 单测） | `AudioDeviceWatcher`、`CaptureControl` 默认设备恢复 3 次/显式 `device_lost`、`DeviceCatalog` | 单测覆盖解析/状态/默认恢复常量；真实硬件切换未逐项人工执行 | 需按 `docs/AUDIO_CAPTURE_V22.md` 人工验收，不得写成 VERIFIED |
