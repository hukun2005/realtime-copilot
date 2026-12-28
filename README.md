# RealTime Copilot

Windows 实时 AI 会议助手：采集电脑输出音频（可选麦克风）→ 流式语音识别 → 识别问题 → DeepSeek 流式生成口语化答案 → 桌面悬浮窗展示。支持 **独立运行** 与 **DeepSeek Harness 集成** 两种模式。

## 当前状态

**Phase 1、Phase 2-A（音频协议）、Phase 2-B（WASAPI 采集）、Phase 2-C（采集控制面与安全）、P2-C.1 / P2-C.2（控制面加固）、P3 流式 ASR 运行时、P4 问题检测、P5 回答运行时（RAG → SSE → 答案事件）、V2.0 / V2.1 / V2.1.1 / V2.1.2 全部能力已完成并合并到 `main` 并有自动化测试。V2.2 分为两块：截图问答 PR #65–#70（已合并到 `main`）；音频采集专项 PR #71–#74（Electron preload sandbox 修复、Windows 设备/应用/腾讯会议音频源发现、真实进程级 loopback 与回退、Core 来源管理 + Electron UI，按依赖栈拆分为分支，尚未合并，未经授权不合并 PR、不发布安装包）。真实腾讯会议会议语音（Level 4）与 60 分钟长稳未执行，不得宣称腾讯会议自动采集正式完成。** 功能完成度统一以 [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md) 为准，音频专项见 [docs/AUDIO_CAPTURE_V22.md](docs/AUDIO_CAPTURE_V22.md)，V2.0 审计与分阶段计划见 [docs/AUDIT_V2.md](docs/AUDIT_V2.md)。

当前是可运行、可编译、可测试的跨语言工程：

- 统一协议（JSON Schema → TypeScript / Pydantic / 手写 C# DTO）
- **音频二进制帧协议 v1**：28 字节头 + 640 字节 PCM16LE，跨语言 fixtures 与错误码一致
- Python Core：WebSocket 鉴权、心跳、错误模型、TOML 配置、SQLite 迁移、JSON 日志、**音频帧解析/序号连续性/速率限制/统计/电平**、**采集控制状态机（capture.start/stop、超时、崩溃处理、短期票据）**
- C# 音频进程：连接 Core、握手、心跳、断线识别、**二进制帧发送**、**WASAPI loopback/麦克风采集（48k 立体声 → 16k 单声道 → 20ms 分帧）**、**控制模式（等待 capture.start、上报 audio.status、设备变化检测）**、模拟音频流
- Electron + Vue3 桌面骨架：状态展示、IPC 白名单、Core 连接
- GitHub Actions 四作业 CI（含 Windows 真实 60 秒音频端到端）

## 当前能力状态

| 能力 | 状态 |
|---|---|
| WASAPI loopback / mic 采集、二进制帧 v1 | 已实现 |
| 设备恢复、稳定性报告 | 已实现；真实热插拔 **NOT_VERIFIED** |
| VAD（Energy VAD + 完整 PCM 片段） | 已实现；真实噪声评测 **NOT_VERIFIED** |
| 阿里云 Paraformer 实时 ASR | 已接入；真实 API **PASS**（TTS 测试音频，非会议） |
| WebSocket 连接复用 | **已实现**（P3.3；单连接顺序 run-task/finish-task） |
| Segment 顺序识别 / Partial / Final | **已实现**（每来源串行；partial 仅 UI 临时文本） |
| 持续实时流式 ASR（逐帧不切段） | **尚未实现**（后续项，不等同于连接复用） |
| 真人会议识别质量 | **NOT_MEASURED**（仅有 TTS 评测） |
| Deepgram Provider（Segment 级） | 代码已实现；真实连接 **NOT_VERIFIED**（无 API Key） |
| ASR 运行时（Manager/协调器/广播） | 已实现，Mock 测试通过 |
| 转写装配 / 缓冲 / SQLite 持久化 | **已实现**（P3.4；真实 WASAPI + Paraformer 2 分钟链路 PASS） |
| 问题检测引擎（P4） | **TESTED**：规则检测/分类/追问/状态机；人工标注集评测通过，非真实会议 |
| Core API（RI-6b） | 知识库检索/RAG 上下文/简历/个人资料/回答控制/GitHub 关联与分析 API 已接 |
| 桌面端（RI-6） | **TESTED（逻辑）**：六视图切换、答案事件订阅、悬浮窗四区布局/历史/快捷键/内容保护/草稿撤销与 T6–T7 延迟上报已接入（PR #48/#53/V2.1/V2.1.1/V2.1.2）；Electron 实机与屏幕共享兼容性 **BLOCKED** |
| RAG（RI-5） | **TESTED**：项目证据/通用知识分离、引用、降级、Hybrid 检索与置信度、Prompt Injection 隔离，已接入回答运行时；真实用户语料评测 **BLOCKED** |
| 知识库（RI-4） | **TESTED**：FTS5 四类来源、过滤、去重、Hybrid（FTS5 + LIKE + 重排）检索；向量语义检索未做 |
| 代码分析（RI-3） | **TESTED**：Tree 扫描、敏感排除、静态符号、证据报告、v5 版本、知识库写入与 API；UI 未做 |
| GitHub 关联（RI-2） | **TESTED**：公开仓库读取、候选匹配、v4 状态存储、静态分析写入知识库、Core API；OAuth/PAT UI 未做 |
| 简历解析（RI-1） | **TESTED**：后端/API/最小桌面 UI、规则项目提取；未做 LLM 抽取 |
| LLM Review / 问答 | **TESTED（Mock）**：Answer Runtime + 后台 Review（不阻塞首段）+ RAG 注入 + SSE 流式 + 取消 + 答案事件协议 + 证据等级门禁/流式风险；真实 DeepSeek 非流式/Review PASS，真实流式 **BLOCKED**（无 Key） |
| 30 分钟 ASR 联合测试 | **PASS**（真实 WASAPI + 连接复用 + 转写落库；TTS 音频） |
| 60 分钟 ASR 联合测试 | **PASS**（双来源 + 连接复用 + 转写落库；TTS 音频，非真人双讲） |
| Windows 音频设备/应用会话自动发现 | **TESTED + Windows 实机 Level 3**：完整设备模型（默认/全部/状态/可用性/格式）、`IMMNotificationClient` 热插拔监听、Audio Session→进程树映射、浏览器级归并；静态发现接口 `/api/audio/sources|scan|select|status` |
| 腾讯会议音频源识别 | **TESTED + 实机发现（Level 3）**：进程名/路径/产品信息/父子关系/会话 PID 联合评分，区分 `NOT_FOUND/APP_FOUND/SESSION_FOUND/AUDIO_ACTIVE/CAPTURE_AVAILABLE/CAPTURING/DATA_RECEIVED/FAILED`；浏览器入会仅标记浏览器级；**真实会议语音 Level 4 NOT_RUN（BLOCKED）** |
| 进程级 loopback（按进程采集） | **TESTED + Windows 实机 Level 3**：真实 `WasapiRecorderBuilder.WithProcessLoopback`（`BuildAsync`、进程树包含/排除、目标退出检测）；需 Windows 10 Build 20348+，不满足时明确原因并回退；tone-player 采集 199 帧/198 有声，隔离测试无关进程 149 帧/0 有声；腾讯会议真实入会采集 **Level 4 NOT_RUN** |
| 音频来源管理与自动回退 | **TESTED + Windows 实机 Level 3**：策略 `auto/loopback_only/prefer_tencent_meeting/manual_app/manual_device`、显式切换先停旧再启新、进程退出自动回退系统回环（`fallbackHistory`）、并发 start 去重、generation 隔离、旧 sidecar 退出；30 分钟真实系统回环长稳见 `docs/reports/audio-soak-30m-loopback.json`，60 分钟 NOT_RUN |
| ASR 评测数据集（合成 TTS） | **已建立**（P3.5；11 个样本，真实会议录音不入库） |
| CER/WER 工具 | **已实现**（P3.5；含归一化、micro/macro、静音幻觉） |
| Provider 对比（合成 TTS） | **PARTIAL**：Aliyun PASS（CER 12.54%）；Deepgram **NOT_RUN**（无 Key） |
| Segment 延迟（合成 TTS） | **已测**：Aliyun finalization P50 771.9ms / P95 2,228.2ms；非会议实时延迟 |
| 真实会议 WER | **NOT_MEASURED** |
| 腾讯会议 / 微信 PC 兼容 | **NOT_VERIFIED** |
| 桌面悬浮窗（四区布局/快捷键/内容保护/历史/草稿撤销） | **TESTED（逻辑）**；Electron 实机与会议软件共享兼容性 **BLOCKED** |
| Partial 提前草稿（V2.1.1，默认关闭 `RTC_PARTIAL_ANSWER`） | **TESTED（Mock）**：同 Segment 单次请求/受控重试、Final 确认复用/替换/撤销（含已完成草稿）、草稿指标；真实 ASR 延迟收益 **BLOCKED** |
| 端到端延迟追踪 T0–T7（V2.1.2） | **TESTED（Mock/FakeProvider）**：T0 优先真实最后有效语音帧（否则标记 `estimated`）、T6 仅首个可读 delta、T7 在 nextTick+rAF 且 DOM 可见后记录；真实 DeepSeek/ASR/Electron 延迟 **BLOCKED** |
| 快捷截图与截图运行时（V2.2 PR1/PR4） | **TESTED（逻辑/注入 Provider）**：默认 `Ctrl+Shift+Q`，全屏/当前显示器/框选，多显示器与 DPI 坐标映射，独立 `ScreenshotRuntime` 状态机、requestId 幂等、并发上限、单任务取消、超时、受控重试、追问/重新分析/重新生成；真实 Windows Electron 实机截图与多屏 DPI **BLOCKED** |
| 截图 OCR + 可配置 Vision（V2.2 PR2） | **TESTED（FakeProvider）**：本地 RapidOCR 优先（中英文/代码/公式/表格识别编排），OCR 不足/失败时在用户显式启用远程 Vision 后补充并互相降级；未安装 RapidOCR 返回 `ocr_not_configured`；真实 OCR 精度与真实 Vision API **BLOCKED** |
| 编程题专项回答（V2.2 PR3） | **TESTED（FakeStream）**：六段式（题目理解/解题思路/完整代码/复杂度分析/测试用例/代码解释），支持 Python/Java/C++/JavaScript/TypeScript/Go/C#/SQL，题目指定语言优先于用户偏好，追问隔离截图上下文并防 Prompt Injection；真实 DeepSeek 生成效果 **BLOCKED** |
| 语音/截图双模式隔离（V2.2 PR4） | **TESTED（注入 Provider）**：保留现有 `AnswerRuntime`，新增独立 `ScreenshotRuntime` 与 `screenshot.*` 协议事件；独立 requestId/状态/取消/上下文，语音与截图并发互不覆盖；共享简历与知识库但分别注入；新增并发与交叉取消测试 |
| 悬浮窗双模式 UI/UX（V2.2 PR5） | **TESTED（格式化/状态/IPC 白名单/构建）**：基于既有 `Overlay.vue` 增加语音/截图模式入口，截图顶部状态、中部识别与六段回答、底部追问/重新分析/重新生成/简洁详细/清除/历史，代码高亮/复制/滚动/长代码；真实 Electron 实机视觉、滚动、剪贴板与多显示器 DPI **BLOCKED** |
| 截图隐私与性能治理（V2.2 PR6） | **TESTED（本地注入）**：截图仅存临时目录并定期清理过期文件；支持主动保存、清除当前、清空历史；日志不记图片原始内容/API Key；T0–T7 截图链路指标与加速长稳 150 轮有界；**30 分钟真实截图长稳未执行**，真实 API 与 Windows 实机验收 **BLOCKED** |

性能目标（问题识别至首 Token P50 < 1s / P95 < 2s）尚未在真实环境测量；现有延迟数据仅为 ASR Segment 级合成 TTS 测量与本地 FakeProvider/Mock 基线，详见 [TEST_PLAN.md](TEST_PLAN.md) 与 [docs/PERFORMANCE.md](docs/PERFORMANCE.md)。

## 设计文档

| 文档 | 内容 |
|---|---|
| [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md) | **功能完成度统一入口**（NOT_STARTED / IN_PROGRESS / IMPLEMENTED / TESTED / VERIFIED / BLOCKED）与真实环境验证记录 |
| [docs/AUDIO_CAPTURE_V22.md](docs/AUDIO_CAPTURE_V22.md) | V2.2 音频采集专项：原有能力审计、设备/应用/腾讯会议发现、进程级 loopback 与兼容性、策略/回退、测试矩阵（Level 1–4）、隐私与人工验收、已知未完成项 |
| [docs/AUDIT_V2.md](docs/AUDIT_V2.md) | V2.0 全仓库审计：架构、重复功能、技术债、安全风险、测试覆盖、分阶段计划 |
| [ARCHITECTURE_REVIEW.md](ARCHITECTURE_REVIEW.md) | 对 DeepSeek Harness 仓库的事实审查、可复用模块、风险与未知问题 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 目标架构：双模式、三进程、数据流、安全与隐私模型 |
| [PLUGIN_API.md](PLUGIN_API.md) | Harness 插件契约、事件协议 v1、Provider 接口、运行时配置 |
| [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) | 十阶段的文件、任务、依赖、验收标准 |
| [TEST_PLAN.md](TEST_PLAN.md) | 测试分层、延迟测量协议、安全测试、兼容矩阵 |
| [BUILD_LOG.md](BUILD_LOG.md) | 实际执行记录与真实测试结果 |
| [SECURITY.md](SECURITY.md) | 信任边界、令牌、文件加固、日志脱敏、不做输入注入 |

## 仓库结构

```text
packages/protocol/       # 协议事实源：事件 JSON Schema、音频帧协议、生成的 TS/Python 模型、跨语言 fixtures
services/copilot-core/   # Python FastAPI：事件通道、音频帧接收与统计、SQLite、配置、日志
services/audio-capture/  # C# + NAudio：WASAPI loopback/麦克风采集、二进制音频发送、控制模式与模拟源
apps/desktop/            # Electron 主进程 + Vue3 渲染进程（状态展示）
scripts/e2e-smoke.ps1    # 真实 Core + 真实 C# 客户端的握手冒烟
scripts/e2e-audio.ps1    # 真实 Core + 真实 C# 客户端 60 秒音频帧传输与丢帧检测
scripts/capture-smoke.ps1 # 真实声卡 loopback 采集 + 电平校验（PASS/SKIP/FAIL，需音频设备）
scripts/e2e-control.ps1 # 真实 Core + 真实 sidecar 的控制面端到端
scripts/control_client.py # ui 角色驱动 capture.start/stop 的测试客户端
scripts/e2e-audio-sources.ps1 # V2.2 真实音频源发现/进程级采集/回退/切换/释放端到端验证
scripts/audio-soak.ps1   # V2.2 真实音频采集长稳测试（静音真实 WASAPI 流，输出 JSON 摘要）
scripts/capture-stability.ps1 # 30 分钟稳定性采样与报告
tools/capture-probe.ps1 # 机器可读诊断报告（系统/设备/参数/统计）
tools/tone-player/       # 诊断工具：通过 WASAPI 播放测试音，仅供 capture-smoke 使用
tests/fixtures/          # 测试数据（Phase 2-B 起加入音频样本）
```

依赖方向：`apps/desktop` → `packages/protocol`；`services/copilot-core` → `packages/protocol`；`services/audio-capture` 只依赖线上协议。不存在反向依赖。

## 环境要求

| 工具 | 版本（本项目验证环境） |
|---|---|
| Windows | 10 22H2 / 11（音频采集在 Phase 2） |
| Node.js | 24.22.1（`>=22.19`） |
| pnpm | 11.28.5 |
| Python | 3.13.15（`>=3.11`） |
| uv | 0.13.9 |
| .NET SDK | 10.0.404（LTS，目标框架 `net10.0`） |

## 快速开始

```powershell
# 1) 依赖
uv sync                 # Python 工作区（core + protocol）
pnpm install            # protocol + desktop

# 2) 启动 Core（自动分配回环端口，写入 %LOCALAPPDATA%\RealTimeCopilot\runtime.json）
uv run python -m copilot_core

# 3) 另开一个终端：桌面端
pnpm -C apps/desktop build
pnpm -C apps/desktop start

# 4) 音频进程：控制模式由 Core 拉起；也可独立运行发送 60 秒模拟音频
dotnet build services/audio-capture/AudioCapture.csproj -c Release
# 5a) 模拟音频（无需声卡，CI 使用）
dotnet services/audio-capture/bin/Release/net10.0/audio-capture.dll --simulate-audio --seconds=60 --drop-every=500

# 5b) 真实采集：系统输出 + 可选麦克风
dotnet services/audio-capture/bin/Release/net10.0/audio-capture.dll --capture-loopback --seconds=60
dotnet services/audio-capture/bin/Release/net10.0/audio-capture.dll --capture-loopback --capture-mic --seconds=60

# 5c) 列出音频端点
dotnet services/audio-capture/bin/Release/net10.0/audio-capture.dll --list-devices
```

Core 的配置来自 `%LOCALAPPDATA%\RealTimeCopilot\config.toml`，可用 `RTC_*` 环境变量覆盖（例如 `RTC_SERVER_PORT`、`RTC_LOG_LEVEL`、`RTC_DATA_DIR`）。非法配置会让进程以退出码 2 结束。

### V2.2 截图问答本地配置与隐私规则

```powershell
# OCR：默认 rapidocr（本地处理，需安装 rapidocr_onnxruntime 或 rapidocr；disabled/none 可关闭）
$env:RTC_OCR_PROVIDER = "rapidocr"
# 编程题默认语言偏好（题目明确指定语言时以题目为准）
$env:RTC_SCREENSHOT_LANGUAGE_PREFERENCE = "python"   # python/java/cpp/javascript/typescript/go/csharp/sql
# 回答详细程度：detailed（默认）或 concise
$env:RTC_SCREENSHOT_STYLE = "detailed"
# 截图运行时资源上限（默认并发 3、任务表 50、单任务超时 120s、可重试识别错误重试 1 次）
$env:RTC_SCREENSHOT_MAX_CONCURRENT = "3"
$env:RTC_SCREENSHOT_MAX_TASKS = "50"
$env:RTC_SCREENSHOT_TIMEOUT_SECONDS = "120"
$env:RTC_SCREENSHOT_MAX_RETRIES = "1"

# Vision 默认关闭。只有显式开启并配置兼容图像理解服务后，低置信度/OCR 失败才会把图片发送到该服务。
$env:RTC_VISION_ENABLED = "true"
$env:RTC_VISION_BASE_URL = "https://your-vision-endpoint/v1"
$env:RTC_VISION_MODEL = "gpt-4o-mini"
$env:RTC_VISION_API_KEY = "..."   # 也可用 RTC_VISION_API_KEY_ENV 指定其他环境变量名
# 回答生成仍需 DEEPSEEK_API_KEY（仅环境变量注入，禁止写入源码/日志/GitHub）
```

- 截图默认保存在 `%TEMP%\realtime-copilot\screenshots`（启动时与每小时清理过期临时截图；清除当前/清空历史也会清理），不上传到无关服务；主动「保存截图」由系统保存对话框选择目标位置。
- 截图图片不写入 Core 数据库与日志；`GET /api/screenshot/config` 只返回是否配置 Key（`apiKeyConfigured`），不返回 Key 值；Vision base URL 在日志/描述中脱敏。
- `setContentProtection` 仅作为符合系统与会议软件规则的隐私选项，不宣传为绝对不可检测；本工具不提供绕过监考、规避会议检测或隐瞒被禁止 AI 使用的功能。

## 测试

| 范围 | 命令 | 当前结果（2026-12-26 基线） |
|---|---|---|
| Python（协议 + Core + 音频 + 控制面 + ASR + 检测 + 回答 + 知识库/简历/GitHub） | `uv run pytest -q` | 720 passed, 3 skipped（V2.1.2 分支） |
| Python 静态检查 | `uv run ruff check .` | All checks passed |
| C# | `dotnet test services/audio-capture/tests -c Release` | 91 passed |
| 协议（TypeScript） | `pnpm -C packages/protocol test` | 35 passed |
| 桌面（Vue/主进程逻辑） | `pnpm -C apps/desktop test` | 68 passed（10 文件，含 V2.1.2 T6/T7 与草稿撤销测试） |
| 类型检查 | `pnpm -r --if-present run typecheck` | 通过（含 vue-tsc） |
| 握手端到端 | `pwsh -File scripts/e2e-smoke.ps1` | PASS |
| 音频端到端（60s） | `pwsh -File scripts/e2e-audio.ps1 -Seconds 60` | PASS：2995 帧、注入 6 次丢帧全部识别 |
| 真实采集冒烟 | `pwsh -File scripts/capture-smoke.ps1` | PASS（三态判定）：峰值 -4.4 dBFS |
| 控制面端到端 | `pwsh -File scripts/e2e-control.ps1` | PASS：300 帧、idle、无进程残留 |
| 30 分钟稳定性 | `pwsh -File scripts/capture-stability.ps1 -Minutes 30` | 报告见 `.artifacts/stability` |

详细结果与命令输出见 [BUILD_LOG.md](BUILD_LOG.md)。

## 协议约定

- JSON Schema 是事件协议的唯一事实源：`packages/protocol/schema/events.v1.json`。
- 音频二进制协议：`packages/protocol/audio-frame.v1.md`（28 字节头 + 640 字节 PCM16LE，668 字节/帧）。
- 修改事件协议后必须运行 `pnpm -C packages/protocol generate` 并提交生成结果；CI 会用 `git diff --exit-code` 校验两者同步。
- 修改音频帧格式必须同步：Python `audio/frame.py`、C# `AudioFrameCodec`、fixtures 生成脚本与协议文档。
- 所有事件共用信封：`v` / `type` / `eventId` / `requestId?` / `ts` / `payload`。
- 未知事件被忽略（前向兼容），版本不兼容与结构错误会回 `system.error` 并关闭连接。

## 安全

录音必须由用户主动开启；本地服务只监听 `127.0.0.1`；令牌随机生成且不进日志；**没有任何向会议软件注入文字或模拟输入的代码路径**。详见 [SECURITY.md](SECURITY.md)。

## 阶段进度

| 阶段 | 状态 |
|---|---|
| P0 架构审查与设计 | 完成 |
| P1 基础工程（协议 / Core / 音频骨架 / 桌面骨架 / CI） | 完成 |
| P2-A 音频二进制协议与 Core 接收通道 | 完成 |
| P2-B Windows 音频采集（WASAPI） | 完成（设备级 loopback + 可选麦克风） |
| P2-C 采集控制面、票据、诊断 | 完成 |
| P2-C.1 控制面并发与清理加固 | 完成 |
| P2-C.2 最终加固（锁外 spawn、任务绑定、票据边界） | 完成 |
| P2-D / P2-D.1 音频可靠性 | 按来源统计、Channel、稳定性、设备恢复策略与 loopback 能力探测完成；实机热插拔与目标应用验证 NOT_VERIFIED |
| P3 / P3.2.2 流式 ASR | VAD、会话级 Provider 运行时、Deepgram 参数与自检脚本完成；真实识别 **NOT_VERIFIED**（无 Key） |
| P4 问题检测 | 完成（TESTED：规则检测/分类/追问/状态机；人工标注集，非真实会议） |
| P5 DeepSeek 问答 | 完成（TESTED Mock：Answer Runtime/Review/RAG/SSE/取消/答案事件；真实流式 BLOCKED 无 Key） |
| P6 Electron 悬浮窗 | 悬浮窗四区布局/置顶/透明度/字号/内容保护/自定义快捷键/历史/草稿撤销已实现（TESTED 逻辑，见 PR #53 与 V2.1/V2.1.2）；Electron 实机与屏幕共享兼容性 **BLOCKED** |
| P7 Harness 集成 | 未开始 |
| P8 独立运行 | 未开始 |
| P9 性能优化 | 本地 FakeProvider 基线已建立（首 Token P50 15 ms / 取消 P95 0.2 ms / 旧答案覆盖 0 次，见 [docs/PERFORMANCE.md](docs/PERFORMANCE.md)）；V2.1.1 取消 Review 前置等待、极速首段与 Partial 草稿已实现；V2.1.2 T0–T7 计时口径与 provisional 指标已实现并 TESTED（Mock）；真实 LLM/ASR/Electron 延迟 **BLOCKED** |
| P10 Windows 打包 | 未开始 |

### V2.0 升级进度（分阶段 PR，已合并到 main）

| 阶段 | 内容 | PR | 证据 |
|---|---|---|---|
| 阶段一 | 全仓库审计、统一状态文档、协议一致性修复 | #49 | [docs/AUDIT_V2.md](docs/AUDIT_V2.md)、[docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md) |
| 阶段二 / 四 / 六 | 回答引擎 V2、个人知识模型与 GitHub 证据、Hybrid RAG | #50 | `test_answer_engine_v2.py`、`test_answer_v2_eval.py` |
| 阶段三 | ASR 术语表、重试、延迟与评测指标、双来源触发策略 | #51 | `test_asr_v2.py` |
| 阶段四 / 六 | GitHub 静态分析 API 与知识库融合（事实/推断/待确认） | #52 | `test_github_analysis.py` |
| 阶段五 | 桌面悬浮窗、设置页、全局快捷键、内容保护开关 | #53 | `apps/desktop/tests/overlay-*.test.ts` |
| 阶段七 / 八 / 九 | 性能基线、数据导出与清空、端到端 Mock 集成、验收清单 | #54 | `test_performance_baseline.py`、`test_data_governance.py`、`test_e2e_mock_pipeline.py`、[docs/ACCEPTANCE_V2.md](docs/ACCEPTANCE_V2.md) |

真实环境（真实 DeepSeek Key、真实 ASR、真人会议语料、设备热插拔、30 分钟采集、会议软件屏幕共享兼容性、Electron 实机）均为 **BLOCKED**，详见 [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md) 与 [docs/ACCEPTANCE_V2.md](docs/ACCEPTANCE_V2.md)。

### V2.1 / V2.1.1 / V2.1.2 专项（源码缺陷修复 / 真实性强化 / 1 秒极速响应 / 合并后质量治理）

- **V2.1（已合并 `main`，PR #55–#62）**：源码缺陷与内存治理、AI 回答真实性（证据等级门禁/流式风险/质量评估）、ASR 术语/数字/Partial-Final 稳定性、实时链路延迟分解与自适应 VAD、Electron 轮询防重入/窗口恢复/快捷键生命周期、30 分钟压力测试、RAG 评测与检索优化、数据安全与文档统一。
- **V2.1.1（已合并 `main`，PR #63）**：取消回答前同步 LLM Review 前置等待（改为后台复核不阻塞首段）、极速首段回答与精简 Prompt、ASR Partial 提前草稿（`RTC_PARTIAL_ANSWER`，默认关闭）、VAD 句尾静音可配置（默认 300ms）、RAG 按需注入提速、悬浮窗首段流式展示、T0–T7 延迟追踪与客户端上报。
- **V2.1.2（分支 `fix/v2.1.2-provisional-lifecycle-latency`，PR 待审查，未合并）**：同一 Segment Provisional 请求幂等与生命周期状态机（受控重试/并发锁/有界状态）、Final 确认复用/替换/撤销（含已完成草稿撤销事件 `answer.cancelled{draft:true}` 与历史清理）、延迟样本草稿状态与 provisional 指标（创建/确认/复用率/替换率/撤销率/失败率、草稿首段显示分位、Final 确认/替换耗时、重复模型请求计数）、T6 仅首个可读 `answer.delta`、T7 在 Vue `nextTick` + `requestAnimationFrame` 且 DOM 实际可见后记录、T0 优先真实最后有效语音帧（缺失标记 `estimated`）、Mock/真实 Provider 延迟分离、文档状态统一。
- 详细状态与测试证据：[docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md)（V2.1 / V2.1.2 章节）
- 交付报告：[docs/DELIVERY_V2_1.md](docs/DELIVERY_V2_1.md)
- 真实环境项（真实 Key、真人语料、Electron/多显示器/屏幕共享实机、真实 ASR/DeepSeek 延迟、30/60/120 分钟真实采集）仍为 **BLOCKED**，未用模拟结果冒充。
