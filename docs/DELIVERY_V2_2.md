# RealTime Copilot V2.2 交付报告（截图问答 + 双模式）

> 日期：2026-12-28；分支链基于 `origin/main`（main 基线 `6dfa8c9`，V2.1.2 PR #64 合并后）。
> **未经授权未合并任何 PR，未发布安装包。** 真实环境验证与自动化（注入 Provider/FakeClock）严格区分，未执行项不得标 PASS。

## 1. PR 清单与 CI 状态

| PR | 标题 | 链接 | 基线分支 | CI 状态 |
|---|---|---|---|---|
| PR1 #65 | 截图架构、快捷键与截图采集 | https://github.com/hukun2005/realtime-copilot/pull/65 | main | Python / .NET / Node / Windows E2E 4/4 SUCCESS |
| PR2 #66 | OCR/Vision Provider 与图片识别 | https://github.com/hukun2005/realtime-copilot/pull/66 | feature/v2.2-phase1-screenshot | 4/4 SUCCESS |
| PR3 #67 | 编程题专项回答引擎 | https://github.com/hukun2005/realtime-copilot/pull/67 | feature/v2.2-phase2-ocr-vision | 4/4 SUCCESS |
| PR4 #68 | 语音与截图双模式任务隔离 | https://github.com/hukun2005/realtime-copilot/pull/68 | feature/v2.2-phase3-programming-answer | 4/4 SUCCESS |
| PR5 #69 | 悬浮窗双模式 UI/UX 升级 | https://github.com/hukun2005/realtime-copilot/pull/69 | feature/v2.2-phase4-dual-mode | 4/4 SUCCESS |
| PR6 #70 | 性能、隐私、端到端测试与文档收尾 | https://github.com/hukun2005/realtime-copilot/pull/70 | feature/v2.2-phase5-overlay-ui | 见本节末尾记录 |

CI 作业名：`Python (core + protocol)`、`.NET (audio-capture)`、`Node (protocol + desktop)`、`Windows end-to-end (core + audio-capture)`。

- PR #65–#69：4 项全部 SUCCESS（`gh pr view --json statusCheckRollup` 于 2026-12-28 核实）。
- PR #70：创建后复核时 Python / .NET / Node 为 SUCCESS，Windows end-to-end 仍在运行；最终状态请以 GitHub PR 页面为准（未把进行中项写作通过）。

## 2. 各 PR 实现内容

### PR1 #65：截图架构、快捷键与截图采集（Desktop）
- 默认全局截图快捷键 `Ctrl+Shift+Q`（可自定义、冲突检测、重新注册、退出注销，不影响既有快捷键）。
- 三种截图方式：全屏、当前显示器、手动框选（独立框选覆盖窗 `region.html`）；支持多显示器/DPI 缩放坐标转换、取消、超时、尺寸与数量/大小限制。
- 截图渲染态 `ScreenshotOverlayState`（独立于语音 `OverlayState`，历史有界 20）与 IPC 固定白名单；临时截图目录与过期清理基础。
- 修改文件：`apps/desktop/region.html`、`src/main/{main,screenshot-capture}.ts`、`src/preload/preload.ts`、`src/renderer/{App.vue,region.ts,services/screenshot-state.ts}`、`src/shared/{screenshot,ipc,bridge,overlay}.ts`、`vite.config.mts`、`tests/{screenshot-capture,screenshot-state,preload-whitelist,overlay-settings,shortcut-registry}.test.ts`。
- 测试：新增/扩展桌面截图采集、状态与快捷键测试；桌面测试与构建通过。

### PR2 #66：OCR/Vision Provider 与图片识别（Core）
- 统一图片理解接口与结构化结果（`questionText/programmingLanguage/requirements/constraints/inputFormat/outputFormat/examples/codeBlocks/tables/diagrams/confidence/recognitionWarnings` + `source/uncertain/timings`）；图片数量/大小/类型校验，`ScreenshotImage.data` 不进入 repr。
- 本地 RapidOCR 优先（`RapidOcrProvider`，兼容 `rapidocr_onnxruntime`/`rapidocr`，未安装返回 `ocr_not_configured`）；中文/英文/混排/代码/公式/表格/多行文本由识别提示与解析覆盖。
- 独立可替换 Vision Provider（OpenAI 兼容 Chat Completions 图像输入）；**不假设 DeepSeek 支持图片**；默认关闭，通过 `RTC_VISION_ENABLED` + `RTC_VISION_BASE_URL` + Key 环境变量显式配置；Key 不进入描述/日志/错误；baseUrl 脱敏；超时/401/403/402/404/429/5xx/网络错误映射。
- `ProblemRecognizer` 编排 OCR 优先、Vision 补充、互相降级；不确定时 `uncertain` + 警告，不编造未见条件。
- 修改文件：`services/copilot-core/src/copilot_core/screenshot/{__init__,models,ocr,vision,recognizer,factory}.py`、`tests/{test_screenshot_ocr_v22,test_screenshot_vision_v22,test_screenshot_recognizer_v22}.py`。
- 测试：OCR/Vision/Recognizer 共 35 用例通过（注入/FakeProvider）。

### PR3 #67：编程题专项回答引擎（Core）
- 六段式回答模板：题目理解 / 解题思路 / 完整代码 / 复杂度分析 / 测试用例 / 代码解释；复杂度含时间/空间及推导；测试用例覆盖正常/空输入/单元素/极端/重复/边界/异常；支持简洁/详细。
- 支持 8 种语言：Python、Java、C++、JavaScript、TypeScript、Go、C#、SQL；题目指定语言优先于用户偏好（`RTC_SCREENSHOT_LANGUAGE_PREFERENCE`）。
- `ScreenshotAnswerContext` 保留截图任务上下文（有界主回答/最近 6 条追问/单条长度），防 Prompt Injection（不可信内容标签包裹），支持追问与重新生成。
- 修改文件：`screenshot/{__init__,programming}.py`、`tests/test_screenshot_programming_v22.py`。
- 测试：11 用例通过（注入流式文本）。

### PR4 #68：语音与截图双模式任务隔离（Core + Protocol + Desktop）
- 协议 Schema 新增 7 个 `screenshot.*` 事件与 payload 定义，重新生成 TS/Python 模型，更新 `EVENT_TYPES` 与 7 个 fixtures；Schema 唯一事实源，非 answer 事件信封 required 保持兼容。
- `ScreenshotRuntime` 独立状态机 `capturing→preprocessing→recognizing→answering→completed` 与 `cancelled/failed/timeout`；独立 requestId 幂等不重复执行；并发上限（3）、有界任务表（50）、单任务取消、超时（120s）、可重试识别错误受控重试（默认 1 次）；追问/重新生成/历史清理；未知异常不泄漏。
- `ScreenshotLatencyTracker` T0–T7 与 OCR/Vision/DeepSeek 首 Token/首段显示/完整回答分项；样本有界 200，仅保存时间/状态/provider/model/耗时，不保存图片/题目/回答/密钥。
- Core API：`GET /api/screenshot/config`、`POST /api/screenshot/analyze`、`GET/DELETE /api/screenshot/history`、`POST /api/screenshot/{id}/cancel|follow-up|regenerate`、`GET /api/screenshot/{id}`、`POST /api/screenshot/latency/client`（全部 token 鉴权）；`/api/latency/metrics` 增加 `screenshot` 分项；`/api/data` 导出与清理纳入截图数据。
- Desktop：`ScreenshotEventGate`（有界 64，过滤终态后/重复/乱序 delta）与 `CoreConnection` 独立转发；主进程截图分析/取消/追问/重新生成/延迟上报接线；preload 白名单扩展。
- 保留现有 `AnswerRuntime`，语音与截图任务/事件/上下文/取消完全独立；共享内存知识库等公共设施但分别注入。
- 修改文件：`packages/protocol/{schema/events.v1.json,src/index.ts,src/generated/types.ts,python/copilot_protocol/{envelope,models}.py,fixtures/screenshot.*.json}`、`services/copilot-core/src/copilot_core/{app.py,screenshot/{__init__,latency,protocol,runtime}.py}`、`apps/desktop/src/{main/{main,core-connection,screenshot-events}.ts,preload/preload.ts,shared/{bridge,ipc,screenshot}.ts,renderer/services/screenshot-state.ts}`、对应测试 `test_screenshot_{runtime,api}_v22.py`、`tests/screenshot-events.test.ts`、`preload-whitelist.test.ts`。
- 测试：Python runtime 20 + API 11 用例；桌面事件门控/状态/IPC 测试；协议 42 passed；包含并发与双向交叉取消测试。

### PR5 #69：悬浮窗 UI/UX 升级（Desktop）
- 基于既有 `Overlay.vue`（不重复创建悬浮窗）新增「语音问答 / 截图问答」双模式入口；语音模式行为保持不变。
- 截图顶部：模式、任务状态、截图时间、识别状态、取消任务 + 三种新建截图；中部：本地预览、识别结果（题目/语言/置信度/要求/约束/输入输出/示例/代码/表格/图表/警告/不确定提示）、六段式回答（长代码独立滚动、轻量语法高亮、一键复制）；底部：继续提问、重新分析（复用原截图内存副本）、重新生成、详细/简洁切换、清除当前截图、历史记录（有界 20、可切换）。
- 桌面 T6 首段显示在 rAF 后上报 `/api/screenshot/latency/client`；复用字号/不透明度/内容保护/窗口大小多显示器记忆。
- 修改文件：`apps/desktop/src/{main/main.ts,preload/preload.ts,renderer/{Overlay.vue,overlay.css,services/{screenshot-format.ts,screenshot-state.ts}},shared/{bridge,ipc}.ts}`、`tests/{screenshot-format,preload-whitelist,screenshot-state}.test.ts`。
- 测试：新增格式化/解析/高亮/长代码测试；桌面 111 passed（当时）并 typecheck/build 通过。

### PR6 #70：性能、隐私、端到端测试与文档收尾
- 隐私：截图主动保存（系统保存对话框，`0o600`）、清空截图历史（Core DELETE + 内存副本 + 临时文件清理）、每小时清理过期临时截图（24h）、退出释放定时器/内存副本。
- 端到端测试 `test_screenshot_e2e_v22.py`（6 用例）：场景 A/B/C/D/G/H。
- 文档同步：`README.md`、`docs/PROJECT_STATUS.md`、`ARCHITECTURE.md`、`TEST_PLAN.md`、`SECURITY.md`、`docs/PERFORMANCE.md`（本交付报告）。
- 修改文件：`apps/desktop/src/{main/main.ts,preload/preload.ts,renderer/Overlay.vue,shared/{bridge,ipc}.ts}`、`apps/desktop/tests/{preload-whitelist,screenshot-format}.test.ts`、`services/copilot-core/tests/test_screenshot_e2e_v22.py`、`README.md`、`ARCHITECTURE.md`、`TEST_PLAN.md`、`SECURITY.md`、`docs/{PROJECT_STATUS,PERFORMANCE,DELIVERY_V2_2}.md`。

## 3. 自动化测试报告（本机 Windows，PR6 分支）

| 范围 | 命令 | 结果 |
|---|---|---|
| Python Core | `.venv\Scripts\python.exe -m pytest -q services/copilot-core/tests` | **755 passed, 3 skipped** |
| Python 静态检查 | `.venv\Scripts\python.exe -m ruff check services/copilot-core/src services/copilot-core/tests packages/protocol/python` | All checks passed |
| 协议 | `pnpm -C packages/protocol test` | **42 passed** |
| 桌面 | `pnpm -C apps/desktop test` | **112 passed**（15 文件） |
| 桌面类型检查/构建 | `pnpm -C apps/desktop run typecheck && pnpm -C apps/desktop build` | 通过 |
| C# | `dotnet test services/audio-capture/tests/AudioCapture.Tests.csproj -c Release --nologo` | **91 passed** |

V2.2 自动化均为注入 Provider/FakeClock/TestClient，不代表真实 OCR/Vision/DeepSeek/Electron 结果。场景 A–H 对应见 `TEST_PLAN.md` 末尾表格；H 为 150 轮加速有界测试，真实 30 分钟未执行（NOT_RUN）。

## 4. 未完成事项与 BLOCKED

| 项目 | 状态 | 说明 |
|---|---|---|
| 真实 RapidOCR 中英文/代码/公式/表格精度 | BLOCKED | 未安装 RapidOCR 引擎/缺少真实截图样本；仅 FakeEngine 编排测试 |
| 真实 Vision 兼容图像理解服务 | BLOCKED | 需用户提供服务地址、模型名与 API Key（仅环境变量） |
| 真实 DeepSeek 流式编程题回答质量与延迟 | BLOCKED | 需 `DEEPSEEK_API_KEY`；当前仅注入流式文本测试 |
| Windows Electron 实机截图/多显示器 DPI/框选/快捷键冲突/剪贴板/滚动/保存对话框 | BLOCKED | 需 Windows 图形会话实机人工验收 |
| 30 分钟真实截图链路长稳 | NOT_RUN | 仅有 150 轮加速有界测试；需真实 Provider 与实机执行后记录 |
| 会议软件屏幕共享保护兼容性 | BLOCKED | `setContentProtection` 仅作隐私选项，不保证全部共享场景不可见 |
| API Key 安全存储（safeStorage/DPAPI） | NOT_STARTED | 仍仅环境变量注入，不写入源码/日志/GitHub |

## 5. 需要用户提供的 API Key 与外部资源

1. `DEEPSEEK_API_KEY`（Core 文本回答与编程题生成必需；仅环境变量）。
2. 本地 OCR 引擎：`pip install rapidocr_onnxruntime`（或 `rapidocr`）；否则 OCR 返回 `ocr_not_configured`。
3. （可选）兼容 OpenAI Chat Completions 图像输入的 Vision 服务：`RTC_VISION_ENABLED=true`、`RTC_VISION_BASE_URL`、`RTC_VISION_MODEL`、`RTC_VISION_API_KEY`（或 `RTC_VISION_API_KEY_ENV`）。
4. Windows 图形会话实机（Electron 桌面端、多显示器不同 DPI/缩放、真实屏幕内容与会议软件）用于实机验收；真实 30 分钟长稳需配置上述真实 Provider 后单独执行。

## 6. Windows 实机验收步骤

1. 配置环境变量（`DEEPSEEK_API_KEY`；可选安装 RapidOCR 并配置 `RTC_VISION_*`）；启动 Core 与桌面端。
2. 按 `Ctrl+Shift+Q` 验证框选截图，悬浮窗顶部立即反馈；分别测试全屏/当前显示器/框选与 Esc/右键取消、快捷键自定义与冲突提示。
3. 在多显示器不同缩放比例下验证截图区域与坐标正确；检查截图临时目录 `%TEMP%\realtime-copilot\screenshots` 与保存对话框。
4. 截图中文、英文、代码、公式、表格，核对识别文本、置信度、`uncertain` 与警告提示，确认未看清条件不被编造。
5. 截图编程题，核对六段回答（题目理解/解题思路/完整代码/复杂度/测试用例/代码解释）、8 种语言切换/偏好、复制代码、长代码滚动、简洁/详细、追问、重新分析、重新生成、清除当前、历史与清空历史。
6. 语音问答进行中发起截图任务，两者并发正常；取消截图任务不影响语音，取消语音任务不影响截图回答；分别检查事件与展示互不覆盖。
7. 检查 `/api/screenshot/config` 不返回 Key、日志不含图片原始内容/Key、远程 Vision 仅在显式启用后调用；验证 `setContentProtection` 在目标会议软件中的实际行为并如实记录。
8. 调用 `GET /api/latency/metrics` 查看 `screenshot.runtime` 与 `screenshot.latency`，使用 `RTC_LATENCY_ENV=real-screenshot` 与注入数据分开保存；连续运行 30 分钟观察内存/任务残留并单独记录结果。
