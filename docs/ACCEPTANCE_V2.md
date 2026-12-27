# V2.0 Windows 真实环境验收清单

> 原则：没有真实设备、真实语音、真实服务与真实 Windows 桌面操作，不得标记 PASS。
> 状态取值：PASS（有实机证据） / FAIL / BLOCKED（缺条件） / 自动化覆盖（有自动化测试但不等同实机 PASS）。
> 本次升级（2026-12-26）未执行任何实机 GUI / 真实服务验收，以下 1–17 项中未标注「自动化覆盖」的均为 **BLOCKED**，需人工在 Windows 实机执行并回填证据。

## 0. 环境准备

1. 安装依赖：`uv sync`（`services/copilot-core`）、`pnpm install`（仓库根）、`.NET 10 SDK`（`services/audio-capture`）。
2. 设置环境变量（不要写入仓库/配置文件）：`DEEPSEEK_API_KEY`、（可选）`RTC_ASR_PROVIDER`、阿里云/Deepgram 对应 Key、`GITHUB_TOKEN`（可选）。
3. 构建并启动：`pnpm -C apps/desktop build` → 启动 Core（`uv run --project services/copilot-core python -m copilot_core` 或按 README 的开发命令）→ `pnpm -C apps/desktop start`。
4. 隐私声明：仅在获得面试参与方许可、符合会议规则的前提下录音/采集；音频默认不持久化，转写文本落本机 SQLite。

## 1. 验收项

| # | 验收项 | 操作步骤 | 预期结果 | 自动化证据 | 当前状态（本次） |
|---:|---|---|---|---|---|
| 1 | 首次安装 | 全新目录安装依赖并构建 Core / 音频进程 / 桌面端 | 无缺失依赖、构建成功 | CI（python/dotnet/node） | BLOCKED（未实机执行安装） |
| 2 | 首次启动 | 启动 Core 与桌面端，观察主窗口 | 显示 Core 已连接；无报错弹窗 | `test_health.py`、`test_ws*.py`、桌面 `core-state.spec.ts` | BLOCKED（未实机启动 Electron） |
| 3 | 配置 API Key | 在系统环境变量设置 `DEEPSEEK_API_KEY` 后重启 Core | Core 装配 `answer_runtime`；日志不打印密钥 | `test_logging.py`、`test_answer_runtime_app.py` | BLOCKED（无真实 Key）；API Key 安全存储（DPAPI）NOT_STARTED |
| 4 | 选择音频设备 | 打开采集前选择 loopback / mic 设备 | 设备列表来自音频进程真实枚举；选择持久化 | C# `DeviceTests` | BLOCKED（无实机音频设备操作） |
| 5 | 启动采集 | 在桌面端点击「开始采集」，观察状态区与 `/healthz` | 状态变为正在聆听；`roles.audio > 0`；无未授权自动采集 | `test_capture_*.py`、`test_answer_runtime_app.py`、桌面 PR #48 生命周期测试 | BLOCKED（实机采集） |
| 6 | 播放面试语音 | 用另一台设备/播放器播放面试官语音（中英文混合、技术术语） | loopback 采集到声音；悬浮窗出现 partial/final 转写；用户本人 mic 语音默认不触发回答 | `test_asr_v2.py`、`test_answer_runtime_app.py` | BLOCKED（无真实语音与设备） |
| 7 | 检查转写 | 对照真实问题文本检查转写结果与修订历史 `GET /api/asr/revisions` | 技术术语尽量正确；保留原始识别与修订；无重复 final | `test_asr_v2.py`、`test_transcript_*.py` | BLOCKED（真实 ASR 质量未测） |
| 8 | 检查问题识别 | 观察问题区题型/追问标记；非问题语句不触发 | 问题被识别并分类；追问关联到父问题；低置信度由 Review 复核 | `test_answer_engine_v2.py`、`test_e2e_mock_pipeline.py` | 自动化覆盖（Mock）；真实语音下准确率 BLOCKED |
| 9 | 检查回答质量 | 提问简历项目问题、通用技术问题、无证据问题 | 有证据项目问题引用 `[简历]/[代码推断]`；无证据不编造经历/数据；口语简洁；可切换风格 | `test_answer_engine_v2.py`、`test_answer_v2_eval.py` | 自动化覆盖（Mock SSE）；真实 LLM 效果 BLOCKED |
| 10 | 检查流式输出 | 观察回答区逐字出现、完成后状态一致 | 首 Token 及时出现；`answer.completed` 与累计 delta 一致；超时/失败有提示 | `test_answer_runtime.py`、`test_answer_engine_v2.py`、`test_answer_protocol.py`、`test_fast_response_v211.py` | 自动化覆盖（Fake/Mock）；真实延迟 BLOCKED（见 `docs/PERFORMANCE.md` 第 6 节） |
| 11 | 检查悬浮窗 | 设置页显示悬浮窗；验证置顶、不抢焦点、透明度、字号、拖拽、风格切换、历史切换、草稿/已撤销状态 | 悬浮窗置顶且不抢焦点；参数即时生效并持久化；重启后保留；草稿可确认或撤销且撤销后不显示为有效答案 | 桌面 `overlay-settings.test.ts`、`overlay-state.test.ts`、`answer-latency.test.ts`、`shortcut-registry.test.ts` | 自动化覆盖（逻辑）；Electron 实机 BLOCKED |
| 12 | 检查连续追问 | 先问「项目为什么选择 Redis？」，再问「那如果 Redis 宕机呢？」 | 第二问识别为追问并继承父问题/上一答/主题上下文；旧任务不覆盖新答案 | `test_answer_engine_v2.py`、`test_performance_baseline.py` | 自动化覆盖（Mock）；真实对话 BLOCKED |
| 13 | 检查设备切换 | 采集过程中切换默认音频设备 / 拔插设备 / 重启 sidecar | 自动恢复或明确错误提示；不崩溃；可重新开始采集 | C# 单测 | BLOCKED（需实机热插拔） |
| 14 | 检查断网恢复 | 回答过程中断开网络再恢复 | 失败事件可重试；恢复后新问题正常；不出现旧答案覆盖 | `test_answer_runtime.py`、`test_core_connection` 相关桌面测试 | BLOCKED（需实机网络操作） |
| 15 | 检查 Core 重启 | 重启 Core 进程 | 桌面自动重连；状态恢复；历史记录不丢（SQLite） | 桌面 `core-connection` 测试、`test_storage.py` | BLOCKED（实机重启） |
| 16 | 检查数据删除 | `DELETE /api/data?confirm=true`；以及单份简历删除 | 删除全部本机用户数据与上传文件；导出不再含数据；删除简历级联清理项目知识块 | `test_data_governance.py`、`test_answer_api_v2.py` | 自动化覆盖（API 层）；桌面 UI 入口未做 |
| 17 | 检查退出和再次启动 | 退出桌面端与 Core 再启动 | 无残留进程/全局快捷键已注销；设置与数据仍在；采集未自动开启 | 桌面 `shortcut-registry.test.ts`、`overlay-settings.test.ts` | 自动化覆盖（逻辑）；实机退出 BLOCKED |

## 2. 屏幕共享与隐私专项（单独记录）

| 场景 | 操作 | 预期 | 当前状态 |
|---|---|---|---|
| 内容保护（Windows `SetWindowDisplayAffinity`） | 在设置页开启内容保护后，用会议软件共享屏幕并让另一端查看 | 悬浮窗内容不出现（或仅黑块）；不同软件兼容性需逐个记录 | BLOCKED：需安装腾讯会议 / 微信 PC / Zoom / 钉钉等实机验证 |
| 关闭内容保护 | 关闭开关后重复共享 | 悬浮窗正常可见 | BLOCKED |
| 快捷键冲突 | 与常见会议软件快捷键同时使用 | 冲突项在界面提示且不影响其余快捷键 | 自动化覆盖（`shortcut-registry.test.ts`）；实机冲突 BLOCKED |

**不得宣称内容保护对所有屏幕共享软件都有效**；请按实测结果在 BUILD_LOG / 本文件回填。

## 3. 回填模板

```text
验收日期：YYYY-MM-DD
执行人：
系统版本：Windows xx / 显卡 / 显示器缩放
Core 版本 / 提交：
音频设备：
会议软件与版本：
逐项结果（1–17）：PASS / FAIL / BLOCKED + 证据（截图路径、日志片段、metrics 输出）
屏幕共享专项：
遗留问题：
```

## V2.1 追加实机验收清单（全部当前 BLOCKED，需真实环境执行）

| # | 验收项 | 环境/步骤 | 期望 | 当前状态 |
|---|---|---|---|---|
| 18 | 30 分钟自动化压力测试（真实进程） | 运行 `uv run python scripts/stress_runtime.py --minutes 30 --output docs/reports/stress-30m.json`；另在实机运行 Electron + Core + Sidecar 采集 30 分钟并记录内存/CPU | 无持续无界增长；历史 Map/统计有界；定时器无重复 | 模拟 Provider 30 分钟已跑（见报告）；真实 Electron/C#/音频设备 **BLOCKED** |
| 19 | 60 / 120 分钟压力测试 | 同上 `--minutes 60/120` | 趋势稳定，无泄漏 | **BLOCKED**（未执行实机长时采集；模拟可运行但不等价实机） |
| 20 | 多显示器 / DPI 缩放 / 分辨率变化 | 双屏拔插、125%/150% 缩放、改变分辨率后拖动/恢复悬浮窗 | 窗口不丢失，自动回到可见区域 | 逻辑单测 PASS；实机 **BLOCKED** |
| 21 | 屏幕共享保护真实兼容性 | 腾讯会议/飞书/Teams/OBS 等逐项开启共享，记录窗口/屏幕/游戏捕获下是否可见 | 如实记录结果，不宣称绝对隐藏 | **BLOCKED**（需安装会议软件实机验证） |
| 22 | 快捷键生命周期 | 系统占用冲突、自定义、页面重载、退出重启 | 冲突提示准确、退出后释放、重载后恢复 | 逻辑单测 PASS；实机 **BLOCKED** |
| 23 | Core 崩溃/重启、Sidecar 重启、网络断开、音频设备拔插 | 实机杀进程/拔插设备/断网 | 状态机进入错误并退避重连，恢复后同步状态 | 逻辑/模拟测试 PASS；实机 **BLOCKED** |
| 24 | 真实 ASR Provider 对比（阿里云 / Deepgram / 可选本地） | 配置真实 Key，用同一语料跑 `evaluate_asr_provider/compare_providers` | 记录 CER/WER/术语/数字/Final 延迟/成本/稳定性 | **BLOCKED**（无真实 Key） |
| 25 | 匿名化真人语音测试集 | 普通话/英文/中英混合/技术问题/连续追问/带噪/不同语速音量 | 单独报告真人 CER/术语/数字指标 | **BLOCKED**（无真人语料与录音条件，不得用合成冒充） |
| 26 | API Key 安全存储实机评估 | 检查 Electron safeStorage/DPAPI 是否落盘、Core 获取方式、日志脱敏 | 不以明文持久化密钥 | 当前实现仅环境变量（未落盘、不入日志）；safeStorage/DPAPI **NOT_STARTED**；实机 **BLOCKED** |
| 27 | 真实 DeepSeek 流式回答真实性 | 配置真实 Key，跑 `evaluation/dataset/truthfulness_v2.jsonl` 人工/模型评审 | 无证据个人经历编造率、降级回答率可测量 | **BLOCKED**（无真实 Key；确定性检查器结果不代表真实模型） |

## V2.1.2 追加验收项（合并后质量治理；真实环境项当前 BLOCKED）

> 自动化已覆盖部分以 Mock/FakeProvider/纯逻辑测试为准，不等同真实环境 PASS。以下实机项需在配置真实 Key、真实 ASR、真人语音与 Electron 实机后逐项回填证据。

| # | 验收项 | 环境/步骤 | 期望 | 当前状态 |
|---|---|---|---|---|
| 28 | 同一问题 Provisional 不重复请求模型 | 开启 `RTC_PARTIAL_ANSWER=1`，真实 ASR 对同一问题连续输出多条 Partial | 同一 Segment 仅 1 次模型请求；完成后继续 Partial 不再请求；失败仅受控重试 | 自动化 PASS（Mock/FakeProvider，20 条 Partial/并发 Partial/受控重试）；真实 ASR **BLOCKED** |
| 29 | Final 否定/替换已完成草稿的撤销 UI | 草稿已完整显示后，面试官最终语句被判定为非问题或内容实质变化；观察悬浮窗与历史 | 收到 `answer.cancelled{draft:true}` 后草稿立即标记“已撤销”、不再作为有效答案显示；新问题不受旧撤销影响 | 自动化 PASS（运行时事件 + `overlay-state.ts` 逻辑）；Electron 实机 **BLOCKED** |
| 30 | T6 首个可读 delta / T7 实际可见显示 | Electron 实机观察首个非空 `answer.delta` 到首段文字可见；测试悬浮窗隐藏/最小化/多显示器/透明度变化 | T6 仅在首个可读 delta 记录（`answer.started`/空 delta 不算）；T7 在 Vue 更新+渲染帧+DOM 可见后记录；隐藏时不上报成功显示；同 request 仅一次 | 自动化 PASS（`answer-latency.test.ts` 纯逻辑）；Electron 实机 **BLOCKED** |
| 31 | T0 真实最后有效语音帧 | 真实 WASAPI loopback + 真人语音，检查 `/api/latency/metrics` 中 `t0Source` 与 `speechEndToFirstDisplayRealT0` | 优先 `vad`（最后有效语音帧）；无法取得时标记 `estimated`，不得将估算 T0 声称为真实 T0 | 自动化 PASS（VAD 时间戳/AsrManager/估算标记）；真实音频 **BLOCKED** |
| 32 | 真实端到端 T0–T7 延迟报告 | 配置真实 DeepSeek/ASR Key，设置 `RTC_LATENCY_ENV=real-interview`，完成真实面试问答后调用 `GET /api/latency/metrics` | 分别记录真实语音结束→首段显示、ASR Final→首段显示、首 Token、provisional 草稿/确认/替换耗时；每项含样本数/成功/失败/未完成展示/P50/P90/P95/环境/来源；Mock 与真实 Provider 数据分开 | **BLOCKED**（无真实 Key 与 Electron 实机；当前仅 Mock/FakeProvider 测试数据） |
