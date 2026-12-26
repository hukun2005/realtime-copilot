# RealTime Copilot 项目状态（唯一事实入口）

> 更新：2026-12-26（V2.1 阶段一至阶段八已分阶段 PR 交付，**未合并**，等待审查；V2.0 全部能力已在 main）。
> 本文件是功能完成度的统一入口；README / TEST_PLAN / IMPLEMENTATION_PLAN 中的状态以本文件为准。
> 配套文档：[AUDIT_V2.md](AUDIT_V2.md)（审计，含 V2.1 缺陷清单）、[PERFORMANCE.md](PERFORMANCE.md)（性能/资源/评测）、[ACCEPTANCE_V2.md](ACCEPTANCE_V2.md)（Windows 实机验收清单）、[DELIVERY_V2_1.md](DELIVERY_V2_1.md)（V2.1 最终交付报告）。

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

## 2. 基线测试证据（2026-12-26，本机 Windows）

| 范围 | 命令 | 结果 |
|---|---|---|
| Python（协议 + Core） | `uv run pytest -q` | 611 passed, 3 skipped（V2 全部合并到 main 后） |
| Python 静态检查 | `uv run ruff check .` | All checks passed |
| C# 音频进程 | `dotnet test services/audio-capture/tests -c Release` | 91 passed |
| 协议（TypeScript） | `pnpm -C packages/protocol test` | 35 passed |
| 桌面（Vue/主进程逻辑） | `pnpm -C apps/desktop test` | 33 passed（含悬浮窗 14 个新测试，main 已合并 PR #53）；V2.1 分支为 **51 passed** |
| 类型检查 | `pnpm -r --if-present run typecheck` | 通过 |

## 3. 功能状态清单

### 3.1 协议（packages/protocol）

| 功能 | 状态 | 实现位置 | 测试 | 已发现问题 / 备注 |
|---|---|---|---|---|
| 事件信封 / Schema 单一事实源 | TESTED | `schema/events.v1.json`、`src/index.ts`、`python/copilot_protocol/envelope.py` | `tests/protocol.spec.ts`、`test_protocol.py` | Schema → TS/Python 生成链可复现（生成后无 diff） |
| 音频帧 v1（28B 头 + 640B PCM） | TESTED | `audio-frame.v1.md`、`audio/frame.py`、C# `AudioFrameCodec` | `test_audio_frame.py`、C# `ProtocolTests` | — |
| Answer 事件协议（started/delta/completed/cancelled/failed/subscribe） | TESTED | `schema/events.v1.json`、`answering/protocol.py` | `test_answer_protocol.py`、`test_ws_answer.py` | **已修复**：Runtime 发出的 `answer.started` 缺 `questionType`、`answer.completed` 缺 `usage`，导致 `to_protocol` 校验失败、WS 答案流中断；`answer.cancelled.reason` 缺少内部原因 `review_rejected`（已扩展枚举并重新生成） |
| 协议版本兼容策略 | TESTED | `envelope.py`、`ws/connection.py` | `test_ws.py` | v1 内新增 `review_rejected` 为向后兼容扩展 |

### 3.2 Copilot Core（services/copilot-core）

| 功能 | 状态 | 实现位置 | 测试 | 已发现问题 / 备注 |
|---|---|---|---|---|
| FastAPI 应用装配 / `/healthz` | TESTED | `app.py` | `test_health.py` | `/healthz` 无鉴权（仅回环），暴露 `sidecarCommand` 等诊断字段，低风险，记录在安全清单 |
| WebSocket 鉴权 / 心跳 / 角色隔离 | TESTED | `ws/connection.py`、`security.py` | `test_ws.py`、`test_ws_audio.py` | — |
| 采集控制状态机 / sidecar 生命周期 | TESTED | `capture/controller.py`、`capture/state.py` | `test_capture_*.py` | 实机热插拔与设备切换 NOT_VERIFIED |
| 音频接收 / 限速 / 统计 | TESTED | `audio/*` | `test_audio_*.py` | — |
| ASR 运行时（Manager/协调器/Provider 注册表） | TESTED | `asr/*` | `test_asr*.py`、`test_aliyun*.py`、`test_deepgram*.py`、`test_asr_v2.py` | V2 已补：技术术语表 `asr/glossary.py`（空格/连写规范化 + 置信度/上下文门槛，保留原始与修订文本）、可重试错误重试（仅在片段尚未产出任何结果时，避免 revision 冲突）、final 延迟 P50/P95、修订记录 `GET /api/asr/revisions`；成本（token/计费）统计仍缺 |
| 问题检测触发策略（双来源） | TESTED | `app.py` | `test_answer_runtime_app.py` | 默认仅 `loopback`（面试官）触发回答，`RTC_QUESTION_SOURCES=loopback,mic` 或 `all` 可显式开启麦克风；避免用户本人回答误触发 |
| 阿里云 Paraformer 实时 ASR | TESTED（真实 API：TTS 音频 PASS，见 BUILD_LOG） | `asr/aliyun.py` | `test_aliyun_*.py` | 真人会议识别质量 NOT_MEASURED |
| Deepgram Provider | TESTED（Mock/单测）；真实连接 BLOCKED（无 Key） | `asr/deepgram.py` | `test_deepgram_*.py` | — |
| 转写装配 / 缓冲 / SQLite 持久化 | TESTED | `transcript/*` | `test_transcript_*.py` | 原始识别结果与修订历史未单独保存 |
| 问题检测（规则/分类/追问/状态机） | TESTED | `detection/classifier.py`、`engine.py`、`followup.py`、`state.py` | `test_detection*.py`、`test_answer_engine_v2.py` | V2 已补细粒度主题（系统设计/算法/数据库/网络/OS/代码实现/项目架构/HR/行为/英文问句）与语言判断、追问链（root→last）；**双来源 ASR final 仍均触发检测（PR3 修复：默认仅 loopback）** |
| 流式回答任务（generation/取消/抢占） | TESTED | `answering/answer_runtime.py`、`models.py`、`publisher.py` | `test_answer_runtime.py`、`test_publisher.py`、`test_answer_engine_v2.py` | V2 已补：整体超时（`answer.failed code=timeout`）、会话历史/追问上下文注入、任务表自动清理、首 Token/取消延迟指标、旧答案覆盖计数恒 0；已修复协议 payload |
| Review 门禁（DeepSeek 结构化 Review + 降级） | TESTED（Mock）；真实 Review 非流式 PASS | `answering/review.py`、`detection/llm.py` | `test_review_service.py`、`test_detection_review_answer.py` | V2 已补：confirmed/uncertain 且题型不同时回填 `question_type`，原始问题文本保留 |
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
| 问题状态机与回答流程联动 | TESTED | `answering/answer_runtime.py` | `test_answer_runtime.py`、`test_performance_baseline.py` | 回答开始推进 `confirmed→answering`、完成 `answered`、取消 `cancelled`、失败/超时 `failed`、Review 拒绝 `ignored`；已被检测层标 `superseded` 的问题不强行改写 |
| 无活跃会话时的答案事件 sessionId | TESTED | `app.py` | `test_e2e_mock_pipeline.py`、`test_answer_runtime_app.py` | **已修复**：回退会话 id 由 `standalone` 改为符合协议模式 `^sess_[A-Za-z0-9_-]{8,64}$` 的 `sess_standalone`，避免无会话时答案事件协议校验失败 |

### 3.3 音频进程（services/audio-capture，C#）

| 功能 | 状态 | 实现位置 | 测试 | 备注 |
|---|---|---|---|---|
| WASAPI loopback / mic 采集、重采样、20ms 分帧 | TESTED（真实采集冒烟见 BUILD_LOG） | `src/Capture/*`、`src/Audio/*` | `tests/*`（91 passed） | 设备热插拔 / 默认设备切换 / 长时间稳定性在本次环境未复测（BLOCKED：无真实面试场景音频设备操作条件） |
| 控制模式（capture.start/stop、audio.status） | TESTED | `src/Control/*` | `test_capture_*.py`、C# `ControlProtocolTests` | — |
| 模拟音频流 / 丢帧注入 | TESTED | `src/Protocol/*` | `FrameStreamerTests`、`CoreClientTests` | — |

### 3.4 桌面端（apps/desktop，Electron + Vue3）

| 功能 | 状态 | 实现位置 | 测试 | 备注 |
|---|---|---|---|---|
| Electron 主进程 / CSP / 自定义协议 / IPC 白名单 | TESTED | `src/main/main.ts`、`src/preload/preload.ts` | `tests/runtime-file.spec.ts`、`core-state.spec.ts` | — |
| Core 连接 / 心跳 / 状态归约 | TESTED | `src/main/core-connection.ts`、`core-state.ts` | `core-state.spec.ts` | 无自动重连退避 |
| 答案事件 store（纯状态机） | TESTED | `src/renderer/services/answer-store.ts` | `answer-store.test.ts` | 未接入主进程 WS 订阅（PR #48 待合并） |
| 简历管理页面 | TESTED（最小 UI） | `src/renderer/App.vue` | 无组件测试 | 上传/激活/删除/编辑项目 |
| GitHub / 代码分析 / 知识库 / 设置页面 | NOT_STARTED | 占位 | — | — |
| 桌面悬浮窗（四区布局、置顶、透明度、字号、内容保护、回答操作/历史/风格） | TESTED（逻辑，已合并 PR #53）；Electron 实机 BLOCKED | `src/renderer/Overlay.vue`、`overlay-state.ts`、`src/main/overlay-settings.ts`、`src/main/main.ts` | `overlay-state.test.ts`、`overlay-settings.test.ts`（PR #53） | 无边框置顶 `showInactive` 不抢焦点；操作：采集/重新生成/简短/详细/取消/风格/历史；设置持久化到 `userData/overlay-settings.json` |
| 全局快捷键（显隐/暂停/风格/重新生成/取消/简短/详细，可自定义） | TESTED（逻辑，已合并 PR #53）；实机冲突 BLOCKED | `src/main/shortcut-registry.ts`、`src/shared/overlay.ts` | `shortcut-registry.test.ts`、`overlay-settings.test.ts`（PR #53） | 默认 `Ctrl+Alt+O/P/X/R/S/[/]`；冲突记录并在界面提示；主窗口「设置」页可编辑保存 |
| 屏幕共享窗口保护 | IMPLEMENTED（`setContentProtection` 开关，已合并 PR #53）；兼容性 BLOCKED | `src/main/main.ts`、`src/renderer/App.vue` | 无自动化（依赖 Electron/OS） | Windows 使用 `SetWindowDisplayAffinity`，不同会议软件兼容性需实机逐个记录；不得宣称全部有效 |
| API Key 安全存储（safeStorage/DPAPI） | NOT_STARTED | — | — | 当前仅 Core 从环境变量读取 `DEEPSEEK_API_KEY`；设置页密钥管理未做 |

### 3.5 工程与 CI

| 功能 | 状态 | 备注 |
|---|---|---|
| GitHub Actions 四作业 CI（python / dotnet / node / windows-e2e） | TESTED | `.github/workflows/ci.yml`；协议生成一致性检查 `git diff --exit-code` |
| PR 合并记录 | 已合并 | #48（桌面答案事件+采集生命周期+Mock E2E）、#49（审计/状态文档/协议修复）、#50（回答引擎 V2）、#51（ASR 优化）、#52（GitHub 分析+知识库）、#54（性能基线/数据治理/端到端集成/验收清单）、#53（桌面悬浮窗）已按顺序合并到 `main`；合并后修复 `app.py` 中 `cancel_answer` 函数重名（旧 `/api/answers/cancel` 处理函数改名 `cancel_answer_legacy`，保留双接口兼容）。#36 `feature/ri-6b-github-api` 已关闭（基于旧 main 已过期，能力由 #52 覆盖；分支保留） |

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
| 30 分钟真实采集 / 设备热插拔 / Core 重启 / 断网恢复 | BLOCKED | 需要 Windows 实机音频设备与人工操作；自动化脚本保留 |
| 屏幕共享隐藏 / 内容保护兼容性（腾讯会议、微信 PC 等） | BLOCKED | 需要安装对应会议软件并实机验证 |
| 桌面 Electron 实机启动 / 安装包 | BLOCKED | 未在本次环境执行打包与 GUI 实机操作 |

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

## 6. V2.1 专项状态（2026-12-26，堆叠 PR 未合并）

> 以下为 V2.1 分支（PR8 含全部前序堆叠提交）的验证结果；V2.0 main 基线仍见第 2 节。
> V2.1 基线：Python **659 passed / 3 skipped**，ruff All checks passed；桌面 **51 passed**（9 文件），typecheck/build 通过；协议 35 passed（未改动协议生成产物）；C# 91 passed（基线，未改动 C#）。

### 6.1 V2.1 功能状态

| 功能 | 状态 | 实现位置 | 测试 / 证据 | 备注 |
|---|---|---|---|---|
| 悬浮窗历史 Map/generations 内存清理 | TESTED | `apps/desktop/src/renderer/services/overlay-state.ts` | `overlay-state.test.ts`（100/1000/10000、当前项保护、reset） | 修复先截断后清理导致永不释放 |
| AnswerRuntime 有界统计/会话回收/句柄回收/去重 | TESTED | `answering/answer_runtime.py` | `test_runtime_governance.py`、`test_realtime_v21.py`、`test_stress_v21.py` | 修复 `_handles` 残留与 cleanup 误删映射 |
| 证据等级门禁 A/B/C/D/NONE + 流式风险状态 + 结构化质量评分 | TESTED（真实 LLM BLOCKED） | `answering/truthfulness.py`、`quality.py`、`answer_runtime.py`、`detection/answer.py`、协议 `AnswerRisk` | `test_truthfulness_v2.py`、`evaluation/dataset/truthfulness_v2.jsonl`、`overlay-state.test.ts` | 流式 started 固定 `reviewing`；`technicalRisk=0` 附 `technical_not_checked` 警告；确定性启发式不等价语义核查 |
| ASR 术语表/数字规范化/final 去重/partial 稳定性/Provider 对比框架 | TESTED（真实 Provider/真人语料 BLOCKED） | `asr/glossary.py`、`asr/numbers.py`、`asr/manager.py`、`evaluation/metrics.py` | `test_asr_v21.py` | 数字规范化保留原文与修订原因；版本号/惯用语保护 |
| 实时链路延迟分解/过期片段/自适应 VAD/partial 预览/重复问题去重 | TESTED（真实音频 BLOCKED） | `asr/vad.py`、`asr/manager.py`、`detection/engine.py`、`answering/answer_runtime.py` | `test_realtime_v21.py` | 自适应 VAD 默认关闭；持续流式 Provider 未接入 |
| 桌面轮询防重入/退避/多显示器窗口恢复/快捷键生命周期 | TESTED（Electron/多屏/共享实机 BLOCKED） | `status-poller.ts`、`window-bounds.ts`、`Overlay.vue`、`App.vue`、`main.ts` | `status-poller.test.ts`、`window-bounds.test.ts` | 复用既有 `CoreConnection` 重连状态机 |
| 长时间运行压力测试与资源采样 | TESTED（模拟 Provider 30 分钟 passed）；实机 BLOCKED | `copilot_core/stress.py`、`scripts/stress_runtime.py` | `test_stress_v21.py`、`docs/reports/stress-30m.json` | 30 分钟：3600 问题/10000 状态更新，RSS 55.5→49.2 MB（峰值 55.9），任务/会话/统计有界，无残留句柄；不代表真实 Electron/C#/Provider |
| RAG 评测集/指标与 Hybrid 检索优化 | TESTED（真实用户语料 BLOCKED） | `evaluation/rag.py`、`knowledge/text.py`、`knowledge/store.py`、`rag/context.py` | `test_rag_v21.py`、`evaluation/reports/rag-v2.json` | Recall@6 0.95 / MRR 1.0 / 错误证据率 0.3043 / 无证据识别率 1.0 |
| Prompt Injection 不可信输入隔离 | TESTED（真实模型抵抗力 BLOCKED） | `detection/answer.py` | `test_security_v21.py` | 标签转义 + 包裹 + 系统规则 |
| 用户资料删除生命周期与一键清空内存状态 | TESTED | `app.py`、`resume/store.py`、`github/store.py`、`detection/*`、`answering/answer_runtime.py` | `test_security_v21.py`、`test_data_governance.py` | 删除简历级联清理孤儿仓库/快照/报告/知识块；清空含内存状态与 stale active_resume_id |
| API Key 安全存储（safeStorage/DPAPI） | NOT_STARTED / BLOCKED | — | — | 当前仅环境变量读取、不落盘、不入日志；实机凭据存储未做 |
| 真实 Windows 验收（V2.1 追加项 18–27） | BLOCKED | `docs/ACCEPTANCE_V2.md` | — | 真实 Key、真人语料、Electron 实机、多显示器/DPI、屏幕共享、设备热插拔、30/60/120 分钟真实采集 |

### 6.2 V2.1 分阶段 PR（均未合并，等待用户授权）

PR1 缺陷复核与内存治理 → PR2 AI 回答真实性 → PR3 ASR 精度 → PR4 实时链路 → PR5 Electron 稳定性 → PR6 长时运行压力测试 → PR7 RAG 评测 → PR8 数据安全/文档/验收。每个 PR 正文含目标、修改文件、核心实现、测试结果、未完成/BLOCKED、风险说明；**未经授权未合并任何 PR，未强推 main**。

### 6.3 V2.1 文档统一说明
- `README.md`、`IMPLEMENTATION_PLAN.md`、`TEST_PLAN.md`、`SECURITY.md`、`docs/PROJECT_STATUS.md`、`docs/AUDIT_V2.md`、`docs/PERFORMANCE.md`、`docs/ACCEPTANCE_V2.md` 已同步 V2.1；修正 `SECURITY.md` 中“API Key 由 safeStorage 持有”的不实描述（实际为环境变量，safeStorage NOT_STARTED）。
- 所有测试数、状态与源码路径对应；模拟 Provider/合成语音结果均明确标注，不写作真实环境验证。
