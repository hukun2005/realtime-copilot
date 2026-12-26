# RealTime Copilot V2.1 最终交付报告

> 日期：2026-12-26　仓库：https://github.com/hukun2005/realtime-copilot
> 原则：不是让系统看起来功能更多，而是让已有能力真正可靠、准确、稳定，并能够经受真实面试场景的检验。

## 1. 最新仓库提交

- `main`（V2.0 基线）：`e27d00b`（V2.0 全部能力已合并）。
- V2.1 分阶段堆叠分支（**均未合并，等待授权**）：
  - `feature/v2.1-phase1-defects`（PR #55）
  - `feature/v2.1-phase2-truthfulness`（PR #56）
  - `feature/v2.1-phase3-asr`（PR #57）
  - `feature/v2.1-phase4-realtime`（PR #58）
  - `feature/v2.1-phase5-electron`（PR #59）
  - `feature/v2.1-phase6-stress`（PR #60）
  - `feature/v2.1-phase7-rag`（PR #61）
  - `feature/v2.1-phase8-security-docs`（PR #62，含 V2.1 全部提交与本报告）

## 2. 审计范围

- 先拉取/核对 `main`、V2.0 合并状态与关键源码，重新确认旧审计结论是否仍成立（不直接沿用）。
- 覆盖：桌面渲染状态与轮询（`Overlay.vue` / `App.vue` / `overlay-state.ts` / 主进程）、回答运行时（`answer_runtime.py` / `quality.py` / `truthfulness.py` / `rag.py` / `detection/answer.py`）、ASR（`manager.py` / `glossary.py` / `vad.py` / `numbers.py`）、知识检索（`knowledge/text.py` / `store.py` / `rag/context.py`）、数据存储与删除（`app.py` / `resume/store.py` / `github/store.py`）、测试与文档。
- 文档统一入口：`docs/PROJECT_STATUS.md`、`docs/AUDIT_V2.md`、`docs/PERFORMANCE.md`、`docs/ACCEPTANCE_V2.md`、`TEST_PLAN.md`、`IMPLEMENTATION_PLAN.md`、`SECURITY.md`、`README.md`。

## 3. 发现的缺陷（源码证据见 `docs/AUDIT_V2.md` 第 8 节）

1. `overlay-state.ts` 先截断历史再清理溢出 Map → 清理集合恒为空，`questions` Map 与 `generations` 永不释放。
2. `AnswerRuntime` 性能统计列表无界；会话/任务/映射无回收；`cleanup()` 可能误删新任务映射；任务首次调度前被取消时 `_handles` 残留（真实句柄泄漏，压力测试发现）。
3. 重复 final 生成不同 Question id 时仍重复提交答案（缺同文本短窗口去重）。
4. `query_terms` 产生跨停用词噪声二元组稀释覆盖率；`search_hybrid` LIKE 不检索 `file_path`、无确定性排序、候选过小、无字段权重、无内容去重；`build_rag_context` 两路未按得分合并。
5. `Overlay.vue` / `App.vue` 使用 `setInterval`，无请求防重入与退避；Core 断开时固定频率持续请求。
6. 悬浮窗位置未持久化，多显示器/分辨率变化后可能丢失。
7. `delete_resume` 未清理孤儿 GitHub 仓库/快照/分析报告/知识块；一键清空只清 SQLite，内存问题/回答/转写与 `settings.active_resume_id` 残留。
8. 外部资料（简历/README/代码/知识库）未以显式不可信边界包裹，存在 Prompt Injection 风险。
9. ASR 重复 final 会重复广播；partial 稳定性与数字修订无度量；中文数字/百分比/时间/日期/版本号未规范化。
10. 文档不实/过期：`SECURITY.md` 声称 API Key 由 Electron `safeStorage` 持有（实际仅环境变量，safeStorage 未实现）；`PROJECT_STATUS.md` 有“Core 连接无自动重连退避”等过期描述。
11. CI 偶发失败：`test_answer_api_v2.py` 重复生成 docx 导致 ZIP 时间戳不同、内容哈希不一致（Linux CI 必现/偶发）。
12. 压力测试脚本本身缺陷：Windows RSS 结构体类型错误导致 RSS=0；长时循环未按 `questions-per-minute` 节流，问题数失控增长（在首次 30 分钟运行中发现并修复）。

## 4. 已修复缺陷

全部 12 项已修复并补测试（第 3 节逐项对应）；无“只改文档不改代码”。真实环境限制项单列 BLOCKED（第 16 节）。

## 5. 核心代码修改

- **PR1 缺陷/内存**：`overlay-state.ts`、`Overlay.vue`、`answer_runtime.py`、`app.py`、`test_runtime_governance.py`、`overlay-state.test.ts`。
- **PR2 真实性**：`truthfulness.py`（新增）、`quality.py`、`answer_runtime.py`、`rag.py`、`detection/answer.py`、协议 `events.v1.json`（AnswerRisk/AnswerRiskReasons + 4 事件可选字段）及生成产物、`evaluation/truthfulness.py`、`evaluation/dataset/truthfulness_v2.jsonl`、`test_truthfulness_v2.py`。
- **PR3 ASR**：`asr/numbers.py`（新增）、`asr/glossary.py`、`asr/manager.py`、`evaluation/metrics.py`、`test_asr_v21.py`。
- **PR4 实时链路**：`asr/vad.py`（`created_at`、可选自适应句尾）、`asr/manager.py`（排队延迟、过期片段、latencyBreakdown）、`detection/engine.py`（`preview`）、`answer_runtime.py`（同文本短窗口去重）、`test_realtime_v21.py`。
- **PR5 桌面**：`status-poller.ts`（新增）、`Overlay.vue`、`App.vue`、`window-bounds.ts`（新增）、`main.ts`、`status-poller.test.ts`、`window-bounds.test.ts`。
- **PR6 长时运行**：`stress.py`（新增）、`scripts/stress_runtime.py`（新增）、`answer_runtime.py`（句柄回收）、`test_stress_v21.py`。
- **PR7 RAG**：`knowledge/text.py`、`knowledge/store.py`、`rag/context.py`、`evaluation/rag.py`（新增）、`evaluation/dataset/rag_v2.jsonl`、`rag_corpus_v2.json`、`evaluation/reports/rag-v2.json`、`scripts/evaluate_rag.py`、`test_rag_v21.py`。
- **PR8 安全/文档**：`detection/answer.py`（`sanitize_untrusted` + `<untrusted_evidence>/<untrusted_profile>` + 系统安全规则）、`detection/state.py`/`engine.py`（`clear`）、`answer_runtime.py`（`clear_all`）、`github/store.py`（孤儿仓库清理）、`app.py`（删除级联 + 一键清空内存/stale 设置）、`test_security_v21.py`、`test_answer_api_v2.py`（CI 偶发修复）、文档统一。

## 6. AI 回答真实性测试结果

确定性检查器在 `evaluation/dataset/truthfulness_v2.jsonl`（11 条，覆盖无经历/仅代码/简历代码不一致/无量化成果/确认项目/通用知识/连续追问/证据不足）上的结果：

| 指标 | 结果 |
|---|---|
| fabricationLeakRate（无证据个人经历编造漏检率） | 0.0 |
| fabricationDetectionRate | 1.0 |
| falseUnsupportedRate（有证据误判为无证据） | 0.0 |
| contributionMisjudgmentRate（个人贡献误判率） | 0.0 |
| correctDowngradeRate（正确降级率） | 1.0 |
| evidenceCitationAccuracy（证据引用准确率） | 1.0 |
| offTopicRate（答非所问识别率） | 1.0 |
| falseSafeRate（未检查误标 SAFE） | 0.0 |

- 证据等级门禁 A（用户确认）/ B（简历记录未确认，保持 reviewing 不判编造）/ C（仅代码）/ D（通用知识）/ NONE 全部按预期；流式 `answer.started` 固定 `risk="reviewing"`，delta 按句检查，完成时合并最终风险与质量检查；无证据个人陈述判 `unsupported` 并给出 caveat delta；失败/超时 `risk="failed"`。
- 限制：上述为**确定性启发式检查器**在固定评测集上的结果，不等价真实 LLM 语义核查，也不代表真实模型在开放面试中的编造率；真实 DeepSeek 生成评估 **BLOCKED**（无真实 Key）。

## 7. ASR 识别评测结果

- 自动化测试（`test_asr_v21.py`）：术语表覆盖任务书要求术语（含中英混合/连写/同音别名受置信度与上下文门槛约束）；数字规范化覆盖百分比/范围/小数倍数/时间/日期/数量，版本号（`Python 3.12`/`版本 3.12`）与惯用语（一个人/一点/千万等）不被误转，保留原始文本与 `NumberChange` 修订记录；final 重复去重（`duplicateFinals`）与冲突报错（`asr_segment_conflict`）；partial 稳定性指标；数字准确率、final 稳定性、Provider 对比框架测试通过。
- 真实 Provider 对比（阿里云 Paraformer / Deepgram / 本地）：**BLOCKED**（无真实 Key），未用 Mock 冒充。
- 匿名化真人语音测试集（普通话/英文/中英混合/带噪/语速音量）：**BLOCKED**（无真人语料与录音条件）；合成/单元测试指标不代表真人准确率。

## 8. 桌面端测试结果

- `pnpm -C apps/desktop test` → **51 passed**（9 文件）；`pnpm -C apps/desktop typecheck` → 通过；`pnpm -C apps/desktop build` → 通过。
- 覆盖：轮询防重入/指数退避封顶/成功后恢复/stop 清理/`pollNow` 防重入；多显示器/分辨率缩小/负坐标/存储读写越界恢复；悬浮窗 100/1000/10000 问题 Map 清理、当前项保护、generations 清理、reset、risk 徽标展示。
- 实机项（多显示器/DPI、屏幕共享兼容性、快捷键冲突、Core/Sidecar 重启、设备拔插）：**BLOCKED**。

## 9. 长时间运行测试结果

**30 分钟自动化压力测试（模拟 Provider，2026-12-26 22:34–23:04，Windows 本机 Python 运行时）**

命令：`uv run python scripts/stress_runtime.py --minutes 30 --questions-per-minute 120 --state-updates 10000 --sample-interval 10 --output ...`，报告：`docs/reports/stress-30m.json`（178 个采样点）。

| 项目 | 结果 |
|---|---|
| 持续时长 | 1800.06s（30 分钟） |
| 问题提交 | 3600（120/min 节流） |
| Provider 调用 / started | 3535 |
| answer.completed / cancelled / failed | 3212 / 276 / 323（含每 11 题模拟超时） |
| 状态更新（metrics/history 读取） | 10000 |
| SQLite 写入 / 锁竞争探测 | 3600 / 1 次（预期内，事务正常恢复） |
| 内存 RSS 基线 → 最终 / 峰值 | 55.5 MB → 49.2 MB / 55.9 MB（增长 **-6.3 MB**） |
| 结束时 trackedTasks / trackedSessions / historySessions | 20 / 4 / 4（上限内） |
| 性能统计样本 | firstToken 200/200、cancel 200/200（有界） |
| 生命周期检查 | trackedTasksBounded / trackedSessionsBounded / historySessionsBounded / firstTokenStatsBounded / cancelStatsBounded / noOldAnswerOverwrite / noLingeringHandles / sqliteOk / memoryGrowthWithinBaseline 全部 true |
| 总判定 | **passed = true** |

- 说明：首次 30 分钟试跑暴露了脚本自身缺陷（Windows RSS 结构体类型错误导致 RSS=0、长时循环未按速率节流），已修复（`stress.py`）并重跑得到上表结果。
- 该结果仅代表 **Python 运行时 + 模拟 Provider**；真实 Electron 主/渲染进程、C# Sidecar、真实音频设备、真实 LLM/ASR 网络与限流、60/120 分钟实机运行均为 **BLOCKED**，未以本结果冒充。

## 10. 内存与性能变化

- 有界结构：`AnswerRuntime` 统计样本 `deque(maxlen=200)`；会话 LRU 32；任务/句柄/映射在 cancel/close/cleanup/clear_all 回收；`AsrManager` 修订记录 50、延迟/排队样本 200、final 去重表 512；桌面历史 20 + Map/generations 同步清理；轮询单一在途请求。
- 延迟分解：`AsrManager.snapshot().latencyBreakdown` 提供 queueP50/P95 与 asrP50/P95；`expiredSegments` 统计丢弃的过旧片段。
- RAG 检索（K=6，脱敏示例语料）：Recall@6 **0.95**、Precision@6 **0.2667**、MRR **1.0**、证据相关性 **0.6957**、错误证据率 **0.3043**、无证据识别率 **1.0**（报告 `evaluation/reports/rag-v2.json`）；修复后 rag_006 命中首位、rag_010 由漏召回变为命中。
- 区分缓存增长与泄漏：以有界结构容量、句柄/任务/会话回收、`oldAnswerOverwrites=0`、`sqliteOk` 等为判据；RSS 波动不直接判定泄漏，报告中记录基线/峰值/增长及环境。
- 真实 Electron/C# 内存、CPU、WS 连接数、真实 SQLite 并发与真实音频链路延迟：**BLOCKED**。

## 11. RAG 评测结果

见第 10 节与 `evaluation/reports/rag-v2.json`；评测集 12 用例（8 类真实面试问题 + 2 无证据），仅 `rag_009` 召回 0.5（期望同时含 `kc_challenge` 与 `kc_code_stock`，实际仅命中前者），其余证据用例 MRR=1。真实用户简历/仓库语料评测 **BLOCKED**（禁止提交真实隐私数据）。

## 12. 安全检查结果

- Prompt Injection：外部内容（简历/README/代码/知识库/上一轮回答/问题转写）经 `sanitize_untrusted`（去控制字符、伪标签转义、长度限制）并包裹 `<untrusted_evidence>/<untrusted_profile>`；系统规则禁止执行资料中的指令；测试通过。残余风险：不能 100% 阻止模型被诱导，真实模型抵抗力 **BLOCKED**。
- API Key：当前仅环境变量读取（`DEEPSEEK_API_KEY`/`ASR_API_KEY`/`GITHUB_TOKEN`），不落盘、不入日志、导出不含密钥；Electron `safeStorage`/DPAPI **NOT_STARTED**；已修正 `SECURITY.md` 不实描述。
- 删除生命周期：删除简历级联清理项目/知识块/孤儿仓库/快照/分析报告/上传文件；一键清空清理全部表、文件、`active_resume_id`、内存问题/转写/回答历史与去重缓存；测试通过。
- 日志脱敏：`JsonFormatter` 对敏感键替换 `[redacted]`，V2.1 测试通过。
- 屏幕共享保护：现状为 `setContentProtection`，真实会议软件兼容性 **BLOCKED**，不宣称绝对隐藏。

## 13. 所有 PR 链接（均未合并）

| 阶段 | PR | 内容 |
|---|---|---|
| PR1 | https://github.com/hukun2005/realtime-copilot/pull/55 | 源码缺陷复核与内存治理 |
| PR2 | https://github.com/hukun2005/realtime-copilot/pull/56 | AI 回答真实性与质量防护 |
| PR3 | https://github.com/hukun2005/realtime-copilot/pull/57 | ASR 术语/数字/Partial-Final 稳定性 |
| PR4 | https://github.com/hukun2005/realtime-copilot/pull/58 | 实时音频链路与问题触发优化 |
| PR5 | https://github.com/hukun2005/realtime-copilot/pull/59 | Electron 状态/轮询/多显示器/快捷键 |
| PR6 | https://github.com/hukun2005/realtime-copilot/pull/60 | 长时间运行压力测试与资源治理 |
| PR7 | https://github.com/hukun2005/realtime-copilot/pull/61 | RAG 评测与检索优化 |
| PR8 | https://github.com/hukun2005/realtime-copilot/pull/62 | 数据安全、文档统一与最终验收 |

## 14. CI 状态

- PR #55–#62 四个检查项（Python core+protocol、.NET audio-capture、Node protocol+desktop、Windows end-to-end）均通过（含修复 CI 偶发失败与压测脚本修复后的重跑；最终以 GitHub PR 页面为准）。
- 本地基线：`uv run pytest -q` → **659 passed, 3 skipped**；`ruff check .` → All checks passed；桌面 **51 passed**、typecheck/build 通过；协议 35 passed（未改协议生成产物）；C# 91 passed（基线，V2.1 未改 C#）。
- 未跳过失败测试、未删除有效断言、未用 Mock 冒充真实环境；模拟 Provider/合成语音结果均明确标注。

## 15. 真实 Windows 验收状态

- V2.0 已记录的真实验收项仍为 **BLOCKED**（真实 DeepSeek/ASR Key、真人会议语料、音频设备热插拔、会议软件屏幕共享兼容性、30 分钟真实采集、Electron 实机）。
- V2.1 追加项 18–27 见 `docs/ACCEPTANCE_V2.md`：全部 **BLOCKED**（仅逻辑单测与模拟压测通过）。**未将模拟结果标记为 VERIFIED。**

## 16. BLOCKED 清单

1. 真实 DeepSeek/ASR/GitHub Key（禁止提交密钥）→ 真实 LLM 回答、真实 Provider 对比、真实模型真实性评测、真实流式风险验证。
2. 匿名化真人语音测试集（普通话/英文/中英混合/带噪/语速音量）→ 真人 CER/术语/数字准确率。
3. Electron 实机：多显示器/DPI 缩放/分辨率变化、窗口置顶/最小化/恢复、屏幕共享在不同会议软件与捕获方式下的兼容性、快捷键系统冲突与重载、Core/Sidecar 崩溃重启、网络断开、音频设备拔插。
4. 真实 Electron 主/渲染进程内存、C# Sidecar 内存/CPU、真实 WebSocket 连接数、真实 SQLite 并发。
5. 30 分钟真实采集（模拟 Provider 30 分钟已完成，但不等价真实音频/Provider）；60/120 分钟压力测试未在实机执行。
6. API Key Windows 安全凭据存储（safeStorage/DPAPI）实现与实机验证（当前 NOT_STARTED，仅环境变量）。
7. 真实用户简历/仓库语料上的 RAG 与真实性评测（隐私禁止提交）。

## 17. 尚未完成的问题

- API Key 安全凭据存储（safeStorage/DPAPI）未实现（NOT_STARTED）。
- 持续流式 ASR Provider 未接入（仅保留 Segment 链路与可选自适应 VAD；需独立技术验证证明收益后再集成）。
- 自适应 VAD 句尾默认关闭，需真实测试集验证后再决定是否默认开启。
- 语义同义改写检索（无向量检索）仍可能漏召回；是否引入向量检索需在更大真实语料上评测证明收益。
- 低置信度问题独立“延迟确认窗口”状态机未新增（沿用 Review 复核与 `preview` 只读提示）。
- 回答真实性与 RAG 评测语料为脱敏示例；真实模型无证据编造率需真实 Key 回填。
- 30 分钟模拟压测已通过（`docs/reports/stress-30m.json`），但 60/120 分钟与真实 Electron/C#/音频设备实机长时运行尚未执行（BLOCKED）。

## 18. 后续建议

1. 授权后按 PR1→PR8 顺序审查合并（禁止未授权自动合并/强推 main）。
2. 在真实 Windows 环境按 `docs/ACCEPTANCE_V2.md` 18–27 逐项验收并回填证据（真实 Key、真人语料、多显示器/DPI、会议软件屏幕共享、设备拔插、长时采集）。
3. 优先实现并实机验证 Electron `safeStorage`/DPAPI 密钥存储，确认无任何环节明文落盘。
4. 用真实 Key 跑真实性评测集与真实 ASR Provider 对比，回填 `docs/PERFORMANCE.md`；若真实语料证明检索不足再评估向量检索。
5. 基于真实音频延迟分解结果再决定是否推进持续流式 ASR 与自适应 VAD 默认开启。
