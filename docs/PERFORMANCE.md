# V2.0 性能基线报告

> 更新：2026-12-26。测量环境：Windows 本机、Python 3.12（uv）、FakeProvider（本地异步生成器）。
> 原则：先建立可复现基线，再优化；禁止为了降低延迟牺牲回答真实性，禁止使用过期缓存回答当前问题。

## 1. 目标与当前状态

| 指标 | 建议目标 | 本地基线（Core 内部，FakeProvider） | 真实环境（真实 LLM / 真实 ASR / Electron 实机） |
|---|---:|---:|---|
| 问题识别至首 Token P50 | ≤ 1000 ms | **15.0 ms**（30 次样本） | BLOCKED：需要真实 `DEEPSEEK_API_KEY` 与网络 |
| 问题识别至首 Token P95 | ≤ 2000 ms | **16.0 ms**（30 次样本） | BLOCKED |
| 完整答案生成 P50 / P95（3 段短答案，每段 2 ms 模拟延迟） | 参考 | 38.8 ms / 46.4 ms | BLOCKED |
| 取消任务响应 P50 / P95 | ≤ 200 ms | **0.1 ms / 0.2 ms**（10 次样本） | 需实机含 IPC/WS 往返再测 |
| 悬浮窗首屏响应 | ≤ 200 ms | 未测（构建产物 `overlay.html` + 约 10 KB JS，Vite 构建 218 ms） | BLOCKED：需要 Electron 实机计时 |
| 旧答案覆盖新答案 | 0 次 | **0 次**（`metrics().oldAnswerOverwrites` 恒为 0；10 连问抢占测试通过） | — |
| 30 分钟连续采集稳定性 | 无非预期中断 | 未测（自动化采集脚本存在，但无真实设备/音频源） | BLOCKED：需要 Windows 实机与真实音频设备 |

说明：
- 上表本地数字只衡量 Core 内部开销（问题已识别 → 运行时 → Provider 产出首个 chunk → 发布 delta 事件），**不包含** 真实 ASR 延迟、DeepSeek 网络往返、以及 Electron 渲染时间。
- 不得把本地 FakeProvider 基线当作「真实面试端到端延迟」的验收结论。

## 2. 复现方式

```bash
# 性能基线与竞态测试（4 个用例，含阈值断言）
uv run --project services/copilot-core pytest services/copilot-core/tests/test_performance_baseline.py -q

# 全量测试
uv run pytest -q

# 桌面构建与测试
pnpm -C apps/desktop test
pnpm -C apps/desktop typecheck
pnpm -C apps/desktop build
```

`tests/test_performance_baseline.py` 覆盖：
1. `test_first_token_latency_baseline`：15 次顺序问答，断言首 Token P50 ≤ 1000 ms、P95 ≤ 2000 ms、旧答案覆盖 0。
2. `test_cancel_latency_baseline`：流式生成中取消，断言 ≤ 200 ms、任务状态 `cancelled`、问题状态 `cancelled`、`cancelP95Ms ≤ 200`。
3. `test_rapid_supersede_never_overwrites_new_answer`：10 个问题连续抢占，断言只有最后一个 `completed`，其余 `cancelled`，旧任务在终态后不再产生任何 delta/completed，旧答案覆盖 0。
4. `test_cleanup_bounds_tracked_tasks`：30 次完成后 `cleanup(keep=10)` 回收 20 个任务，防止长时间运行内存增长。

## 3. 已实施的性能相关设计

| 方向 | 实现位置 | 说明 |
|---|---|---|
| 取消旧任务 | `answering/answer_runtime.py` | 新问题到来先 `cancel(active, reason="superseded")` 再创建新 generation；旧任务在终态后事件被 `_is_current` 拦截（`staleDeltaSuppressed` 计数） |
| 任务回收 | `answering/answer_runtime.py` | 每次提交触发 `cleanup(keep=cleanup_keep)`；`cleanup()` 可显式回收；历史有 `max_history` 上限 |
| 首 Token 指标 | `answering/answer_runtime.py` | `first_token_ms` 记录到任务与 `metrics()`（P50/P95） |
| 超时保护 | `answering/answer_runtime.py` | `asyncio.timeout(answer_timeout_seconds)`，默认 60s，超时发出 `answer.failed(code=timeout, retryable=true)` |
| 检索按需 | `answering/rag.py`、`knowledge/store.py` | Hybrid 检索带 `min_score` 过滤低相关结果；只查激活简历/相关项目；非个人问题不注入简历 |
| 无过期缓存 | `answering/answer_runtime.py` | 不缓存答案；重新生成/新问题一律重新检索与生成 |
| HTTP 复用 | `detection/llm.py` | `DeepSeekClient` 复用单个 `httpx.AsyncClient` 连接池 |
| SSE 流式 | `detection/llm.py`、`answering/protocol.py` | 逐 chunk 解析并发布 `answer.delta`，无整段缓冲 |
| 桌面事件门控 | `apps/desktop`（PR #48 / PR #53） | `AnswerEventGate` + `OverlayState` 按 generation 过滤旧事件，旧任务不覆盖新答案 |
| 发布背压 | `answering/publisher.py` | 每 session 有界队列（默认 100），delta 可丢、终态不可静默丢 |

## 4. 尚未完成 / BLOCKED

- **真实 DeepSeek 首 Token 延迟**：BLOCKED（无 `DEEPSEEK_API_KEY`，禁止提交密钥）。
- **真实 ASR final 延迟**：BLOCKED（无真实 ASR Key 与真人会议语料）；`AsrManager.snapshot()` 已提供 `latencyP50Ms/latencyP95Ms` 供实机采集。
- **悬浮窗首屏 / UI 展示延迟**：BLOCKED（需 Electron 实机 + 真实 Core 计时）。
- **30 分钟采集稳定性与内存/CPU 曲线**：BLOCKED（需 Windows 实机音频设备人工操作）；`docs/ACCEPTANCE_V2.md` 提供验收步骤。
- **RAG 并行检索 / 语义检索**：未做（当前本地 FTS5 + LIKE hybrid 已满足单次检索毫秒级；无本地 embedding 服务，不引入外部付费依赖）。
- **SQLite 查询优化**：当前知识块规模小，未做额外索引/分页优化；需在真实数据量下再评估。

## 5. V2.1 性能与资源治理

### 5.1 运行时内存与并发治理（TESTED）
- `AnswerRuntime`：`_first_token_ms` / `_cancel_latency_ms` 改为 `deque(maxlen=stats_window=200)`；会话索引 `max_sessions=32`（LRU 淘汰非活跃会话）；`cleanup()` 修正映射误删；`cancel/close/cleanup` 回收已完成/取消句柄（修复首次调度前取消导致的 `_handles` 泄漏）；`metrics()` 暴露 `firstTokenCapacity/cancelCapacity/trackedSessions/historySessions`。
- `AsrManager`：final 去重表 FIFO 上限 512；修订记录 `deque(maxlen=50)`；延迟/排队样本上限 200；过期片段直接丢弃（`expiredSegments`）。
- 桌面 `OverlayState`：历史上限 20、`questions` Map 与 `generations` 同步清理；轮询防重入 + 退避（1s→2s→4s→8s→15s 封顶，成功后恢复基础间隔）。

### 5.2 压力测试结果（模拟 Provider，非真实 LLM/ASR）
- CI 快速压测（`test_stress_v21.py`）：180 问题 + 2000 状态更新 + 6 会话（runtime max_sessions=4）+ 取消/重生成/会话释放/Provider 超时/SQLite 锁竞争；断言 `trackedTasks ≤ 24`、`trackedSessions ≤ 4`、`historySessions ≤ 4`、统计样本不超容量、`oldAnswerOverwrites=0`、无残留句柄、SQLite 正常。
- 30 分钟压力测试（2026-12-26 22:34–23:04，模拟 Provider，Windows 本机）：`scripts/stress_runtime.py --minutes 30 --questions-per-minute 120 --state-updates 10000 --sample-interval 10`，报告 `docs/reports/stress-30m.json`（178 采样点）：时长 1800.06s；提交 3600 问题（120/min 节流）、3535 次 Provider 调用（completed 3212 / cancelled 276 / failed 323，含每 11 题模拟超时）、10000 次状态更新、3600 次 SQLite 写入 + 1 次预期内锁竞争探测；RSS 基线 55.5 MB → 最终 49.2 MB（峰值 55.9 MB，增长 -6.3 MB）；结束时 trackedTasks=20、trackedSessions=4、historySessions=4、firstToken/cancel 样本均封顶 200；`oldAnswerOverwrites=0`、`noLingeringHandles=true`、`sqliteOk=true`，总判定 passed。**真实 Electron/C# 进程内存、真实音频设备与真实 Provider 网络行为仍 BLOCKED；60/120 分钟未在实机执行。**

### 5.3 延迟分解（Segment 模式）
- `AsrManager.snapshot().latencyBreakdown`：`queueP50Ms/queueP95Ms`（VAD 产出→ASR 开始）与 `asrP50Ms/asrP95Ms`（ASR 开始→Final）；`expiredSegments` 记录丢弃的过旧片段。
- 完整链路（音频输入→VAD→Segment→ASR→问题识别→回答触发）在真实环境的分段延迟仍 BLOCKED（无真实音频/Key）。

### 5.4 RAG 检索评测（K=6，临时 SQLite + 评测语料）
| 指标 | 数值 |
|---|---|
| Recall@6 | 0.95 |
| Precision@6 | 0.2667 |
| MRR | 1.0 |
| 证据相关性 | 0.6957 |
| 错误证据率 | 0.3043 |
| 无证据识别率 | 1.0 |

报告：`evaluation/reports/rag-v2.json`。仅代表脱敏示例语料；真实用户资料 BLOCKED。

### 5.5 回答真实性评测（确定性启发式，非语义 LLM 评审）
`evaluation/dataset/truthfulness_v2.jsonl`（11 条）+ `tests/test_truthfulness_v2.py`：验证证据等级门禁、流式风险不提前标 safe、无证据个人陈述判 unsupported 并给 caveat、B 级 reviewing、失败 failed。真实 LLM 生成文本的无证据编造率需真实 Key 回填（BLOCKED），当前指标为确定性检查器在评测集上的表现，不代表真实模型整体编造率。
