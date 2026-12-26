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
