# RealTime Copilot V2.0 全仓库审计报告

> 审计时间：2026-12-26。审计对象：`main`（d1b37d2）+ 未合并 PR #48 / #36。
> 方法：源码逐模块阅读 + 基线测试实跑 + 协议生成链复现 + 未合并 PR diff 对比。
> 统一功能状态见 [PROJECT_STATUS.md](PROJECT_STATUS.md)。

## 1. 审计范围与基线

- 克隆最新 `main`（clean，与 origin/main 同步）。
- 未合并 PR：
  - **#48 `feature/p54-desktop-realtime-closure`**（+1077 / -34，CLEAN/MERGEABLE）：桌面答案事件客户端、IPC/preload/AnswerStore 接入、采集生命周期、DeepSeek 诊断与韧性、Mock E2E。**结论：有效前置工作，但按规则未自动合并**，桌面悬浮窗阶段需基于它或在其合并后继续。
  - **#36 `feature/ri-6b-github-api`**（+49 / -3308，mergeable UNKNOWN）：基于旧 main，diff 显示会回退大量已合并的 P5 代码。**结论：已过期，不可合并**；GitHub API 需在最新 main 上重做。
- 基线实跑（Windows，Python 3.13.15 / uv 0.13.9 / Node 24.22.1 / pnpm 11.28.5 / .NET 10.0.404）：
  - `uv run pytest -q` → **545 passed, 3 skipped**
  - `uv run ruff check .` → **All checks passed**
  - `dotnet test services/audio-capture/tests -c Release` → **91 passed**
  - `pnpm -C packages/protocol test` → **35 passed**
  - `pnpm -C apps/desktop test` → **15 passed**
  - `pnpm -r --if-present run typecheck` → **通过**
  - `pnpm -C packages/protocol generate` → 生成结果与仓库一致（可复现）

## 2. 架构审计

### 2.1 Protocol

- JSON Schema（`packages/protocol/schema/events.v1.json`）是唯一事实源，TS/Python 由固定版本生成器生成，CI 校验同步；结构良好。
- 信封 `v/type/eventId/requestId?/ts/payload` 统一；未知事件前向兼容；版本不兼容关闭连接。
- **缺陷（已在本 PR 修复）**：
  1. `AnswerRuntime._execute` 发出的 `answer.started` 缺少必填 `questionType`，`answer.completed` 缺少必填 `usage`。`to_protocol()` 用生成模型 `model_validate` 时直接抛 `ValidationError`；`EventConnection._answer_pump_loop` 捕获异常后退出 → **真实 WS 答案流在第一条事件就断开**。原测试 `test_ws_answer.py` 手工构造了正确 payload，掩盖了该问题。
  2. `answer.cancelled.reason` 枚举缺少 Runtime 内部使用的 `review_rejected`，Review 拒绝时同样无法映射为协议事件。已在 Schema 中扩展该枚举值（向后兼容）并重新生成 TS/Python。
- 待改进：协议测试只覆盖“手工构造的正确样例”，缺少“由真实组件产出 → 校验协议”的契约测试（本 PR 已补 `test_runtime_emitted_payloads_conform_to_schema`）。

### 2.2 Copilot Core

- FastAPI 装配集中在 `app.py`（401 行），职责：lifespan、WS 入口、REST（知识库/简历/RAG）、事件分发。当前无明显重复路由逻辑，但 `app.py` 继续膨胀前应拆分路由模块。
- 职责划分：`audio`（帧/限速/统计）、`capture`（控制面状态机）、`asr`（Provider/Manager/Coordinator/VAD/Stream）、`transcript`（装配/缓冲/持久化）、`detection`（规则检测/分类/追问/状态机）、`answering`（Runtime/Review/RAG/Publisher/Protocol）、`knowledge`、`rag`、`resume`、`github`、`codeintel`、`evaluation`。总体清晰，无平行回答系统。
- **已发现缺陷 / 风险**：
  1. **双来源误触发**：`app.py` 的 `asr_events` 对所有 `asr.final`（`loopback` 与 `mic`）都做问题检测并提交回答。`loopback` 是面试官，`mic` 是用户本人；用户自己的回答会被当成问题触发回答，真实面试中形成干扰/回声。需默认仅 `loopback` 触发（可配置）。
  2. **追问上下文未继承**：`AnswerContext` 已有 `parent_question` / `recent_questions` 字段，但 `RagContextBuilder.build` 从不填充；`FollowUpResolver` 只保留单个主问题 id，无追问链；回答历史（上一问/上一答）未进入上下文。
  3. **分类与 Review 结果未回填**：`AnswerRuntime._execute` 用 `question.question_type` 调 Review，但 `outcome.question_type` 从未写回；低置信度规则分类无法被模型修正。
  4. **回答任务无超时**：Provider 流式生成只有 `httpx` 客户端级超时，`AnswerRuntime` 层无整体超时；上游挂起会长期占用任务。
  5. **任务表增长**：`AnswerRuntime._tasks` / `_question_requests` / `_cancel_reasons` 仅在显式 `cleanup()` 时清理，而 `app.py` 从未调用 `cleanup()` → 长会话内存增长。
  6. **问题状态未联动**：`QuestionEngine` 中问题停留在 `CANDIDATE`，回答完成后未进入 `ANSWERING/ANSWERED`，状态机与运行态脱节。
  7. **RAG 召回弱**：`KnowledgeStore.search` 用 FTS5 `trigram` + 整句引号短语匹配；`RagContextBuilder` 回退 token 把连续中文整段当一个 token，中文自然问句（如“为什么项目使用 Pinia？”）召回差。缺 hybrid 检索、去重、置信度与低相关过滤。
  8. **无回答质量检查**：没有答非所问、编造个人经历、与证据冲突、过长/重复的检查。
  9. **无个人资料模型**：简历、项目、GitHub 仓库/分析、知识块彼此独立；回答 Prompt 未区分「简历/用户确认」「GitHub 代码推断」「通用技术知识」，不满足真实性约束要求。
  10. **REST 覆盖缺口**：main 上无回答控制 API（状态/取消/重新生成/风格切换）、无个人资料 API、无 GitHub/代码分析 API。
  11. **SQLite**：单连接 `check_same_thread=False`、`isolation_level=None`（自动提交），WAL + busy_timeout 已设置；迁移 v1–v6 单向事务。未见连接泄漏；但同步 SQLite 调用在 async 路由中会阻塞事件循环（当前查询轻量，记录为技术债）。
  12. **日志**：`logging_setup.py` 结构化 JSON + 敏感键脱敏 + 截断；未发现把完整转写/密钥写入日志的路径。回答内容/检索证据不应写入日志（实现时保持只记长度/计数）。
  13. **资源释放**：lifespan 顺序关闭 answer stack → capture → asr → transcript → audio → db；`AnswerStack.close` 取消任务并关闭 httpx。ASR Coordinator 有 epoch/generation 防竞态，测试覆盖较好。

### 2.3 Audio Capture（C#）

- WASAPI loopback / mic 采集、48k 立体声 → 16k 单声道 → 20ms 分帧、二进制帧 v1、控制模式、设备变化检测、模拟源均已实现且有 91 个测试。
- 实际设备热插拔、默认设备切换、30/60 分钟真人场景稳定性：历史 BUILD_LOG 有 TTS/模拟记录，本次环境**未复测（BLOCKED）**。
- 未发现重复实现；C# 与 Python 的音频帧编解码有跨语言 fixtures 校验。

### 2.4 Desktop（Electron + Vue3）

- main 仅有：状态总览、简历管理、六视图骨架；IPC 白名单 + `contextIsolation/sandbox/CSP` + `copilot://` 自定义协议，安全基线良好。
- 缺口：答案事件未订阅（PR #48 补）、无悬浮窗/四区布局/置顶/透明度/字号/快捷键/内容保护/API Key 安全存储/自动重连退避/GitHub·分析·知识库·设置页面。
- PR #48 已完成桌面答案事件客户端、IPC/preload/AnswerStore、采集生命周期、DeepSeek 诊断与 Mock E2E；未合并。

### 2.5 AI 与知识库

- Provider 统一在 `DeepSeekClient`（`complete` + `stream` SSE）；`DeepSeekAnswerProvider` / `DeepSeekReviewer` / `ReviewService` / `AnswerRuntime` 复用同一客户端。
- SSE 解析支持多行 data、`[DONE]`、非 JSON 报错；取消通过 `asyncio.CancelledError` 传播关闭响应。
- 缺口：无整体超时；无 token 用量统计（`usage: None`）；无质量检查；无风格预设；Prompt 仅一个简化模板（`build_answer_messages`），未按题型动态组织，未加入证据来源标签与防 Prompt Injection 声明。
- 知识库：FTS5、四类来源（resume/repository/analysis/technical）、项目/来源过滤、chunks 去重已实现；无 hybrid/置信度/删除清理。
- GitHub：公开仓库读取、候选匹配、关联状态存储、Tree 扫描、静态符号分析已实现并有测试；但无 API 编排、无知识块写入、无“事实/推断/待确认”区分。
- 简历：PDF/DOCX 安全解析（大小/页数/ZIP 炸弹/宏/可执行头校验）、规则项目提取、CRUD/激活 API 已实现；无 LLM 抽取；删除不清理上传文件与知识块。

## 3. 重复功能清单

| 候选重复 | 位置 | 结论 |
|---|---|---|
| 回答任务管理 | `detection/streaming.py::AnswerTaskManager` 与 `answering/answer_runtime.py::AnswerRuntime` | `AnswerTaskManager` 是早期单任务实现，未被 `app.py` 使用；`AnswerRuntime` 是现行实现。**不得再新建第三套**；后续可标记 `AnswerTaskManager` 为遗留或让 Runtime 复用其语义 |
| 回答 Prompt 构造 | `detection/answer.py::build_answer_messages` 与 `detection/llm.py::DeepSeekAnswerProvider` | `DeepSeekAnswerProvider.stream` 复用 `build_answer_messages`，无重复；`answer()` 非流式另有一套短 Prompt（保留用于非流式接口，后续统一） |
| Review | `detection/review.py::QuestionReviewer` 与 `answering/review.py::ReviewService` | 前者是规则/可选 LLM 复核（同步），后者是结构化 Review 门禁（异步）；用途不同，保留但需文档说明 |
| 问题类型枚举 | `detection/classifier.py::QuestionType` 与协议 `AnswerQuestionType` | 值一致；新增细分类应作为独立 `topic` 字段，不改协议枚举，避免破坏兼容 |
| RAG 上下文 | `rag/context.py` 与 `answering/rag.py` | 前者构建证据，后者适配 `AnswerContext`；是分层不是重复 |
| 音频/ASR 状态 | `asr/state.py` 与 `capture/state.py` | 独立状态机，合理 |
| 知识块写入 | `knowledge/ingest.py` 与 `resume`/`codeintel` | 目前简历/分析未自动写入知识库；后续在编排层统一调用 `ingest.py`，不要另写存储 |

## 4. 技术债务清单

1. `app.py` 单文件承载路由/装配/事件分发，需拆分。
2. `AnswerRuntime` 任务表未清理；`QuestionEngine` 状态未随回答推进。
3. `detection/streaming.py::AnswerTaskManager` 遗留未标注。
4. RAG 检索算法弱（整句 FTS 短语 + 粗糙 token 回退）。
5. 缺少回答控制 API 与个人资料 API。
6. `DeepSeekClient` 未解析 SSE `usage` 与 `finish_reason`；无请求耗时/重试/取消统计。
7. 简历/分析/仓库未编排写入知识库；GitHub API PR #36 过期。
8. 评测集只有 ASR 合成数据与检测标注；缺回答质量评测集、术语准确率、Partial 稳定性指标。
9. 桌面端缺悬浮窗、快捷键、内容保护、设置、API Key 安全存储。
10. 文档（README/IMPLEMENTATION_PLAN）与源码状态不一致（测试数、P4/P5 状态）。
11. 无性能基准（首 Token P50/P95、取消延迟、旧答案覆盖次数）。
12. `audio` / `capture` 的同步与异步边界、SQLite 同步调用阻塞事件循环。

## 5. 安全风险清单

| 风险 | 位置 | 等级 | 现状 / 建议 |
|---|---|---|---|
| 删除简历残留上传文件与知识块（PII） | `app.py`、`resume/store.py`、`knowledge/store.py` | 中 | 删除简历只删 DB 行；上传的 PDF/DOCX 与 `knowledge_chunks` 仍保留。需级联清理文件与知识块 |
| 用户本人麦克风语音误触发回答 | `app.py::asr_events` | 中 | 双来源都进入检测；应默认仅 loopback 触发 |
| API Key 存储 | 桌面/配置 | 中 | 当前仅环境变量；桌面端接入 safeStorage/DPAPI 尚未实现；禁止明文配置文件 |
| 外部文档/仓库内容 Prompt Injection | `answering/rag.py`、`detection/answer.py`、`github`/`codeintel` | 中 | 检索证据直接拼入 Prompt，未声明“资料非指令”；需在系统提示中明确不可信数据边界，并对外部内容做长度限制/角色隔离 |
| 编造个人经历 | 回答生成 | 中 | 无质量检查与证据约束；需个人资料模型 + 真实性约束 + 质量检查 |
| `/healthz` 未鉴权 | `app.py` | 低 | 仅回环；暴露 `sidecarCommand`、角色计数、内存。可考虑精简或加本地 token |
| 日志敏感数据 | `logging_setup.py` | 低 | 键名脱敏 + 截断；注意不要记录回答正文/转写全文/证据全文 |
| `runtime.json` 明文 token | `security.py` | 低 | 本地能力凭证，ACL 收敛到当前用户；已有文档说明 |
| 非回环客户端 | `ws/connection.py` | 已缓解 | 绑定 127.0.0.1 + 连接来源校验 + 常量时间 token 比较 |
| 任意文件读取 | `main.ts` `copilot://`、`resume/extract.py` | 已缓解 | 路径前缀校验 + 文件名校验 + 大小/类型限制；新增 API 需复用 |
| 音频持久化 | 全链路 | 已满足 | 默认不落盘音频；仅转写文本入库 |

## 6. 测试覆盖情况

- Python 545 个测试覆盖：协议往返/非法输入、WS 鉴权/角色/限速/心跳、采集控制并发与失败收尾、VAD/ASR 生命周期/Provider 单测、转写装配/缓冲/存储、检测/追问/状态机、Review/RAG/Runtime/Publisher/WS 订阅、知识库/简历/GitHub/代码分析、评测指标、安全/日志/配置/存储。
- 缺口：真实组件产出 → 协议校验的契约测试（已补）、回答引擎质量/真实性/风格/追问上下文、回答控制 API、hybrid RAG、术语表、ASR 重试、桌面组件与 IPC 安全、Electron 实机、性能基准、端到端 mock 链路（音频→ASR→检测→RAG→回答→事件）。
- C# 91 个测试、协议 35 个、桌面 15 个；CI 另有 Windows 真实 Core + C# 客户端的 smoke/audio/control 端到端作业。

## 7. V2.0 分阶段开发计划

| 阶段 | 范围 | 交付 |
|---|---|---|
| PR 1（本 PR） | 审计 + 文档统一 + 协议一致性修复 | `docs/AUDIT_V2.md`、`docs/PROJECT_STATUS.md`、README 更新、AnswerRuntime 协议 payload 修复 + 契约测试、Schema 增加 `review_rejected` |
| PR 2 | AI 回答引擎 V2 + 个人资料知识模型 + 追问上下文 + 质量检查 + 风格/重新生成 + 回答控制 API | 细粒度主题分类（含英文问句/HR/系统设计/算法/数据库/网络/OS）、Profile 模型与证据来源、`AnswerContext` 扩展、Prompt 重构（题型结构/风格/真实性/防注入）、`AnswerQualityChecker`、Runtime 超时/历史/清理/Review 类型回填、REST API、评测集 `evaluation/dataset/answer_v2.jsonl` |
| PR 3 | ASR 真实面试专项 + 双来源策略 | 技术术语表（上下文/置信度感知、保留原始与修订）、Manager 重试/超时/延迟统计、术语准确率与 Partial 稳定性指标、仅 loopback 触发检测（可配置）、评测集补充 |
| PR 4 | RAG 深度融合 + GitHub 证据 | Hybrid 检索/去重/置信度/低相关过滤、GitHub 仓库/分析 API（基于最新 main 重做）、分析结果写入知识库、代码事实/推断/待确认分离、防注入边界 |
| PR 5 | 桌面悬浮窗与 UI/UX | 四区悬浮窗、置顶/透明度/字号、可自定义全局快捷键、内容保护开关、风格/重新生成/取消操作、基于 PR #48（待合并）或在其分支上叠加 |
| PR 6 | 安全治理 + 性能基准 + 集成测试与验收 | 简历删除级联清理、数据导出/清理、性能基准（首 Token P50/P95、取消延迟、旧答案覆盖 0 次）、端到端 mock 测试、Windows 真实验收清单与 BLOCKED 记录 |

> 说明：PR 编号按实际执行顺序可能合并（例如回答引擎与个人资料模型可同 PR），但每个 PR 范围独立可审查。

## 8. V2.1 源码级缺陷复核（2026-12-26）

基于最新 main（V2.0 已合并）重新读取源码确认，以下缺陷均先有代码证据再修复：

| # | 文件 / 函数 | 问题 | 触发条件 / 影响 | 修复 | 测试 |
|---|---|---|---|---|---|
| 1 | `apps/desktop/src/renderer/services/overlay-state.ts` `pushQuestions/evict` | 先 `slice(0,HISTORY_LIMIT)` 再 `slice(HISTORY_LIMIT)` 清理 → 清理集合永远为空，`questions` Map 永不释放；`generations` 不清理 | 长时间面试连续提问/多会话切换内存持续增长 | 截断前取出溢出 ID 并同步从 Map 删除；保留当前问题；`reset()`/`sizes()`；generations 按历史引用裁剪 | `overlay-state.test.ts`（100/1000/10000 参数化、当前项保护、generations、reset） |
| 2 | `answering/answer_runtime.py` `_first_token_ms/_cancel_latency_ms/_tasks/_generations/_history/_question_requests/_handles` | 性能统计列表无界；会话与任务映射无回收；`cleanup()` 误删重新生成后的新映射；任务首次调度前被取消时协程不进入 finally 导致 `_handles` 残留 | 长时运行内存增长/句柄泄漏 | `deque(maxlen=stats_window)`；会话 LRU `max_sessions`；`release_session`；cleanup 仅当映射仍指向该任务才删；cancel/close/cleanup 回收已完成句柄 | `test_runtime_governance.py`、`test_stress_v21.py` |
| 3 | `answering/answer_runtime.py` `submit_question` | 仅按 question.id 去重，ASR 重复 final 生成新 id 会重复生成答案 | 重复 final/重复提交浪费 LLM 调用并覆盖当前答案 | 同会话 8s 窗口内相同规范化文本复用原 requestId（有界 64 条） | `test_realtime_v21.py` |
| 4 | `knowledge/text.py` `query_terms`；`knowledge/store.py` `search_hybrid` | 中文二元组跨停用词边界产生噪声词稀释覆盖率；LIKE 不查 `file_path` 且无排序/候选过小；无字段权重与内容去重 | 代码路径/文件名类问题漏召回、重复块占位、排名不稳 | 停用词位置掩码跳过噪声二元组；LIKE 增加 file_path + 确定性排序 + 候选上限 80；字段命中权重；内容去重 | `test_rag_v21.py`、`evaluation/reports/rag-v2.json` |
| 5 | `rag/context.py` `build_rag_context` | 两路检索未按得分合并，技术知识总排在项目证据后；未做内容级去重 | 引用顺序偏差 | 按 score 降序合并 + 内容去重 | `test_rag_v21.py` |
| 6 | `apps/desktop/src/renderer/Overlay.vue` / `App.vue` | `setInterval` 无防重入、无退避；Core 不可用时固定频率持续请求 | 请求重叠、断线时无界重试 | `StatusPoller` 防重入 + 指数退避封顶 + stop 清理 + 恢复连接主动同步 | `status-poller.test.ts` |
| 7 | `apps/desktop/src/main/main.ts` | 悬浮窗位置未持久化/不随显示器变化恢复 | 切换显示器/分辨率变化后窗口丢失 | `window-bounds.ts` 持久化与越界恢复、显示器事件监听 | `window-bounds.test.ts` |
| 8 | `app.py` `delete_resume` / `delete_user_data` | 删除简历后孤儿 GitHub 仓库/快照/分析报告未清理；一键清空只清 SQLite，内存问题/回答历史仍在，`active_resume_id` 残留 | 删除不完整、隐私残留 | 级联清理孤儿仓库及知识块（外键清理快照/报告）；清空内存检测/回答/转写并清理 stale 设置 | `test_security_v21.py` |
| 9 | `detection/answer.py` `build_answer_messages` | 外部资料未用显式不可信边界包裹/伪标签未转义 | Prompt Injection 风险（简历/README/GitHub 内容含指令） | `sanitize_untrusted` 去控制字符/转义标签；`<untrusted_evidence>/<untrusted_profile>` 包裹；系统规则明确不可执行资料中指令 | `test_security_v21.py` |
| 10 | `asr/manager.py` final 处理 | 重复 final 会重复广播；partial 抖动无度量；数字修订未记录 | 重复事件/稳定性不可测 | 相同 segment+文本静默去重、冲突报 `asr_segment_conflict`；partial 稳定性计算；revision 记录 numberChanges | `test_asr_v21.py` |
| 11 | `asr/glossary.py` / 新增 `asr/numbers.py` | 术语表覆盖不足；中文数字/百分比/时间/日期/版本号未规范化 | 真实面试数字与技术术语识别质量不足 | 扩展术语表（受置信度/上下文门槛约束）；规则式数字规范化保留原文与修订记录，保护版本号与惯用语 | `test_asr_v21.py` |
