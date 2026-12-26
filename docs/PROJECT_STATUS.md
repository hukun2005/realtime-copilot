# RealTime Copilot 项目状态（唯一事实入口）

> 更新：2026-12-26（V2.0 升级阶段一审计后重新核对源码、测试与基线运行结果）。
> 本文件是功能完成度的统一入口；README / TEST_PLAN / IMPLEMENTATION_PLAN 中的状态以本文件为准。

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
| Python（协议 + Core） | `uv run pytest -q` | 545 passed, 3 skipped |
| Python 静态检查 | `uv run ruff check .` | All checks passed |
| C# 音频进程 | `dotnet test services/audio-capture/tests -c Release` | 91 passed |
| 协议（TypeScript） | `pnpm -C packages/protocol test` | 35 passed |
| 桌面（Vue/主进程逻辑） | `pnpm -C apps/desktop test` | 15 passed |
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
| ASR 运行时（Manager/协调器/Provider 注册表） | TESTED | `asr/*` | `test_asr*.py`、`test_aliyun*.py`、`test_deepgram*.py` | 无统一术语表；Manager 无 retryable 重试；无 partial 稳定性/术语准确率指标；成本统计缺失 |
| 阿里云 Paraformer 实时 ASR | TESTED（真实 API：TTS 音频 PASS，见 BUILD_LOG） | `asr/aliyun.py` | `test_aliyun_*.py` | 真人会议识别质量 NOT_MEASURED |
| Deepgram Provider | TESTED（Mock/单测）；真实连接 BLOCKED（无 Key） | `asr/deepgram.py` | `test_deepgram_*.py` | — |
| 转写装配 / 缓冲 / SQLite 持久化 | TESTED | `transcript/*` | `test_transcript_*.py` | 原始识别结果与修订历史未单独保存 |
| 问题检测（规则/分类/追问/状态机） | TESTED | `detection/classifier.py`、`engine.py`、`followup.py`、`state.py` | `test_detection*.py` | 缺细粒度主题（系统设计/算法/数据库/网络/OS/HR）与英文问句识别；Review 修正后的 question_type 未应用；**双来源 ASR final 均触发检测（麦克风=用户本人回答也会触发）** |
| 流式回答任务（generation/取消/抢占） | TESTED | `answering/answer_runtime.py`、`models.py`、`publisher.py` | `test_answer_runtime.py`、`test_publisher.py` | 已修复协议 payload；`_tasks`/`_question_requests` 未定期清理，长会话有增长风险；无回答超时控制 |
| Review 门禁（DeepSeek 结构化 Review + 降级） | TESTED（Mock）；真实 Review 非流式 PASS | `answering/review.py`、`detection/llm.py` | `test_review_service.py`、`test_detection_review_answer.py` | 低置信度分类未回填 Review 结果 |
| RAG 自动检索注入（项目证据/通用知识分离） | TESTED | `rag/context.py`、`answering/rag.py`、`knowledge/*` | `test_rag.py`、`test_rag_runtime.py` | FTS5 trigram 整句短语匹配，中文自然问句召回弱；无 hybrid/去重/置信度；追问上下文未注入 |
| 个人知识模型（简历/项目/GitHub 证据 + 溯源 + 真实性约束） | IN_PROGRESS | `resume/*`、`codeintel/*`、`github/*` | `test_resume*.py`、`test_codeintel.py`、`test_github.py` | 简历/项目/GitHub 数据分散，未统一为带来源标记的个人资料模型；回答 Prompt 未区分「简历确认 / 代码推断 / 通用知识」 |
| 回答风格与操作（简短/详细/风格切换/重新生成） | NOT_STARTED | — | — | 仅固定 `answer_style` 字符串字段 |
| 回答质量检查（答非所问/编造经历/矛盾/过长/重复） | NOT_STARTED | — | — | 无 |
| 回答控制 API（状态/取消/重新生成） | NOT_STARTED | — | — | 仅 WS 订阅；main 上无 HTTP API |
| 知识库 FTS5 | TESTED | `knowledge/store.py`、`ingest.py` | `test_knowledge.py`、`test_knowledge_api.py` | 无 hybrid、无删除清理（删简历后知识块残留） |
| 简历解析 PDF/DOCX + 项目提取 | TESTED | `resume/*` | `test_resume*.py` | 删除简历不清理上传文件与知识块（PII 残留） |
| GitHub 仓库读取 / 候选匹配 / 关联存储 | TESTED | `github/client.py`、`store.py` | `test_github.py` | 无 Core API、无分析触发、未写入知识库（PR #36 已过期） |
| 代码分析（Tree 扫描/敏感排除/静态符号/证据报告） | TESTED | `codeintel/*` | `test_codeintel.py` | 无 API 触发、未接入知识库；分析仅为静态符号 |
| 评测：CER/WER、检测标注集、延迟统计 | TESTED | `evaluation/*`、`evaluation/dataset` | `test_eval_*.py` | 缺技术术语准确率、Partial 稳定性、回答质量评测集 |
| SQLite 迁移 v1–v6 | TESTED | `storage/db.py` | `test_storage.py` | — |
| 日志脱敏 / 运行文件加固 | TESTED | `logging_setup.py`、`security.py` | `test_logging.py`、`test_security.py` | — |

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
| 桌面悬浮窗（四区布局、置顶、透明度、字号、内容保护） | NOT_STARTED | — | — | — |
| 全局快捷键（显隐/暂停/风格/重新生成/取消，可自定义） | NOT_STARTED | — | — | — |
| 屏幕共享窗口保护 | NOT_STARTED | — | — | 需实机验证（BLOCKED） |
| API Key 安全存储（safeStorage/DPAPI） | NOT_STARTED | — | — | 当前仅 Core 从环境变量读取 `DEEPSEEK_API_KEY` |

### 3.5 工程与 CI

| 功能 | 状态 | 备注 |
|---|---|---|
| GitHub Actions 四作业 CI（python / dotnet / node / windows-e2e） | TESTED | `.github/workflows/ci.yml`；协议生成一致性检查 `git diff --exit-code` |
| 未合并 PR | 记录 | #48 `feature/p54-desktop-realtime-closure`（CLEAN/MERGEABLE，桌面答案事件+采集生命周期+DeepSeek 诊断+Mock E2E，未合并）；#36 `feature/ri-6b-github-api`（基于旧 main，diff 显示会回退 3308 行，已过期，不可直接合并） |

## 4. 真实环境验证情况（本次升级）

| 项目 | 状态 | 说明 |
|---|---|---|
| Python / C# / TS / Vue 自动化测试 | PASS | 见第 2 节 |
| 真实 DeepSeek API 流式问答 | BLOCKED | 当前环境未配置 `DEEPSEEK_API_KEY`，禁止提交密钥；Mock SSE 测试通过 |
| 真实 ASR（阿里云 / Deepgram） | BLOCKED | 未配置 Key；历史记录仅有 TTS 音频评测，非真人会议 |
| 真人双讲 / 真实面试录音评测 | BLOCKED | 需要用户提供匿名化真实语料；不得上传真实面试录音到第三方 |
| 30 分钟真实采集 / 设备热插拔 / Core 重启 / 断网恢复 | BLOCKED | 需要 Windows 实机音频设备与人工操作；自动化脚本保留 |
| 屏幕共享隐藏 / 内容保护兼容性（腾讯会议、微信 PC 等） | BLOCKED | 需要安装对应会议软件并实机验证 |
| 桌面 Electron 实机启动 / 安装包 | BLOCKED | 未在本次环境执行打包与 GUI 实机操作 |

## 5. 已知未完成事项（V2.0 待办）

1. 回答引擎 V2：问题细分类、个人资料模型与证据溯源、追问上下文继承、回答风格与重新生成、质量检查与真实性约束。
2. 双来源问题检测策略：默认仅 loopback（面试官）触发回答，避免用户本人麦克风语音误触发。
3. ASR：技术术语表、重试/超时/成本延迟统计、Partial 稳定性与术语准确率评测。
4. RAG：Hybrid 检索、去重、置信度、过滤低相关结果。
5. GitHub 分析 API 与知识库写入（代码事实 / 模型推断 / 待用户确认分离）。
6. 桌面悬浮窗与快捷键、隐私保护；API Key 安全存储。
7. 性能基准（首 Token P50/P95、取消延迟、旧答案覆盖 0 次）与安全数据治理（简历删除清理）。
8. 真实环境验收清单执行（需 Key 与实机条件，当前 BLOCKED）。
