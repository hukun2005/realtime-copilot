# 安全模型（Phase 1）

本文说明当前代码**实际**提供的保护，以及它不提供什么。每条都对应代码位置，不写"计划中"的能力。

## 1. 信任边界

```text
用户会话
 ├─ Electron 主进程（Node）        —— 读 runtime.json，连 Core
 ├─ Core（Python, 127.0.0.1）      —— 持有令牌、SQLite、事件总线
 ├─ audio-capture（C#）            —— 读 runtime.json，连 Core
 └─ 其他同用户进程                  —— 能读同一批文件、能连回环端口（见 §7）
```

边界外的东西（其他 Windows 用户、网络对端）无法访问：Core 只绑定 `127.0.0.1`，没有对外监听。

## 2. 监听地址

- 配置模型把 `server.host` 固定为 `Literal["127.0.0.1"]`（`services/copilot-core/src/copilot_core/config.py`），`0.0.0.0` / `::` / 局域网地址在解析期直接抛 `ConfigError`，进程以退出码 2 结束。
- 连接层再做一次纵深防御：`EventConnection._is_loopback()` 只接受 `127.0.0.1` / `::1` 来源，其他来源立即关闭（`ws/connection.py`）。
- 实测：`Get-NetTCPConnection -LocalPort <port> -State Listen` 显示 `LocalAddress=127.0.0.1`。

## 3. 令牌

| 项目 | 实现 |
|---|---|
| 生成 | `secrets.token_hex(32)`，256 位随机，每次 Core 启动重新生成（`security.generate_token`） |
| 传递 | 写入 `runtime.json`，由同机的 UI / 音频进程读取；不经过命令行参数、不经过环境变量 |
| 比较 | `hmac.compare_digest` 常量时间（`security.tokens_equal`） |
| 生命周期 | 进程退出即失效；重启后旧令牌不可用 |
| 传输 | 只在 `hello` 首帧出现一次；服务端不回显、不写日志 |

鉴权失败的行为：回一条 `system.error{code:"auth_failed"}` 后关闭连接；2 秒内未发送 `hello` 回 `auth_timeout` 并关闭（`server.auth_timeout_ms`）。

**所有角色共用同一令牌**：`ui` / `bridge` / `audio` 只在 `hello.payload.role` 上区分，服务端按角色限制可用消息类型（§7），但不校验进程身份。音频角色另有短期一次性票据（§7），但票据同样**不证明进程身份**。

## 4. 文件保护：Windows ACL 与 DPAPI 的真实取舍

`runtime.json` 位于数据目录（Windows 默认 `%LOCALAPPDATA%\RealTimeCopilot`）。

- **POSIX**：`chmod 0600` 是强制语义，`restrict_to_owner()` 返回 `True`。
- **Windows**：`os.chmod` 只影响只读位，**不构成保护**。因此 `security._restrict_windows()` 调用 `icacls`：
  1. `/inheritance:r` 去掉从父目录继承的 ACE；
  2. `/grant:r <当前用户>:F` 只授予当前用户。
  失败时返回 `False` 并记录 `hardened:false` 日志，此时退化为"依赖 `%LOCALAPPDATA%` 的用户级目录 ACL"。

**为什么不用 DPAPI 加密 runtime.json**：DPAPI 的密文绑定加密时的用户（及可选的进程/会话）上下文，且 Electron 的 `safeStorage` 使用自己的格式前缀，Core 用 `CryptProtectData` 生成的 blob 无法被 `safeStorage.decryptString` 解开。若强行加密，三个进程将无法共享同一个令牌——除非再引入一个共享的密钥服务，反而扩大攻击面。因此这里的选择是：

> 令牌视为**本地能力凭证**（证明"你是本用户启动的这个 Core"），而不是长期机密；
> 保护手段 = 用户级目录 + ACL + 每次启动轮换 + 只绑定回环 + 短鉴权窗口。

**API Key 当前实现（V2.1 复核，以代码为准）**：
- 当前没有实现 Electron `safeStorage` / Windows DPAPI 的密钥持久化（`docs/PROJECT_STATUS.md` 标为 NOT_STARTED）。
- Core 通过**环境变量**读取密钥：`DEEPSEEK_API_KEY`、`ASR_API_KEY`、`GITHUB_TOKEN`（`detection/llm.py`、`asr/provider.py`、`app.py`）；仓库与本地数据目录中**不落盘任何 API Key**，`/api/data/export` 不包含密钥，日志敏感键名由 `logging_setup.py` 替换为 `[redacted]`。
- 若后续接入 `safeStorage`/DPAPI，必须确认密钥不会在 Electron/配置文件/SQLite/日志中重新以明文持久化；在实机验证前不得宣称“密钥由安全凭据存储保护”。

## 5. 日志

`logging_setup.JsonFormatter`：

- 敏感键名（`token` / `api_key` / `authorization` / `password` / `secret` / `credential` …）的值一律替换为 `[redacted]`，即使调用方误传。
- 单字段截断到 2048 字符，避免把转写正文写进日志。
- 只输出 JSON 标量与异常摘要，不输出请求体。

测试覆盖见 `services/copilot-core/tests/test_logging.py`。

## 6. Electron IPC

- `contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`。
- preload 只暴露 `src/shared/bridge.ts` 中声明的固定方法，所有 invoke/send 通道必须列在 `src/shared/ipc.ts` 的白名单内（当前含状态、答案、简历、悬浮窗、截图采集/取消/保存/清空/追问/重新分析等固定通道），**没有通用 `send` 或 `invoke`**；`preload-whitelist.test.ts` 校验 preload 与主进程 handler 均不越界。
- 主进程只注册白名单内的固定 handler 与推送通道（`copilot:core-status`、`copilot:answer-event`、`copilot:transcript-event`、`copilot:screenshot-event`、`copilot:overlay-settings`、`copilot:overlay-command` 等）；运行时拒绝任何未列入白名单的通道。
- 页面通过自定义协议 `copilot://app/` 加载（`protocol.handle`，越界路径返回 403），并携带 CSP：`default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'`。使用 `file://` 时 `'self'` 无法匹配打包后的模块脚本，因此没有采用它。

## 7. 音频通道权限与限制

音频帧走独立的二进制协议（`packages/protocol/audio-frame.v1.md`）。当前强制执行的规则：

| 规则 | 实现位置 | 违反时行为 |
|---|---|---|
| 只有 `role=audio` 可以发送二进制帧 | `EventConnection._handle_binary` | `system.error{code:"invalid_role"}` + 关闭 1008 |
| `role=audio` 不能下发 `capture.start` / `capture.stop` | `_dispatch` | `invalid_role`，但不中断音频流 |
| 单帧最大 4096 字节 | `AudioConfig.max_frame_bytes` | `invalid_payload` + 关闭 1009 |
| 每秒最多 200 帧、突发 250 | 令牌桶（`AudioSession`） | 计数 `rate_limited`；1 秒内超过 10 次关闭 1008 |
| 1 秒内无效帧超过 25 | `AudioSession.should_disconnect` | `invalid_payload` + 关闭 1008 |
| 帧级错误不中断音频 | `AudioSession.handle` | 丢弃并计数，连接保留 |
| PCM 不落盘、不进日志 | `InMemoryAudioSink` 只计数 | 仓库中不存在写音频文件的代码路径 |

**角色是自报的**：`hello.payload.role` 由客户端声明，服务端只做白名单校验，**不能证明对端是哪个操作系统进程**。持有 `runtime.json` 令牌的同用户进程可以声明自己为 `audio` 并发送帧。

### 短期音频票据（Phase 2-C 已实现）

目标：把"知道令牌"与"被授权发送音频"分开，并给音频通道一个短时效、可撤销、一次性的凭证。

```text
UI(role=ui) --capture.start--> Core
Core: tickets.begin_session() -> sessionId
      ticket = base64(JSON{p:audio, n:nonce, s:sessionId, e:expiry}) . HMAC-SHA256(secret, body)
      spawn sidecar，通过环境变量 RTC_AUDIO_TICKET 传入（不写日志、不进 argv）
audio: hello.payload.ticket = <ticket>
Core: 校验 HMAC -> session -> 未使用 -> 未过期；消费后该 nonce 立即失效
```

实现位置：`copilot_core/tickets.py`（签发/校验）、`capture/controller.py`（会话开始/结束）、
`ws/connection.py`（role=audio 且票据被要求时校验）。协议字段：`HelloPayload.ticket`（可选）。

强制规则：

- 只有 **Core 拉起的 sidecar** 会被要求出示票据：`/healthz` 的 `capture.sidecarPid` 非空期间，
  `role=audio` 的 hello 必须携带有效票据，否则 `ticket_invalid` + 1008。
- 票据有效期默认 60 秒（`capture.ticket_ttl_seconds`），**到期瞬间即失效**（`now >= expiry`）；
  一次性消费，重放返回 `replayed`；超过 512 字符、非法 Base64、非法 JSON 一律按 `malformed` 拒绝。
- `capture.stop`、sidecar 崩溃、Core 关闭都会结束会话，旧票据随之失效（session 不同即拒绝）。
- 手工启动的 sidecar（`runtime.json` + 令牌）不受影响：没有活跃会话时不要求票据，
  Phase 2-B 的 CLI 用法与测试脚本保持不变。

**并发与生命周期保证（P2-C.1 / P2-C.2）**：每次 `capture.start` 递增会话代次（generation），
子进程的创建在**全局锁之外**完成（持锁登记意图 → 锁外 spawn → 重新持锁确认会话仍有效，
无效则立即终止刚创建的进程）。状态回报必须匹配当前连接与代次，迟到/跨会话消息一律忽略；
`error` 不会被后续迟到消息清除。每个会话持有自己的超时/监听/控制任务，清理只取消本会话任务，
且不会取消当前正在执行的任务。所有失败路径（spawn 失败、启动/停止超时、sidecar 错误、
异常退出、连接断开、Core 关闭）都走同一收尾流程：取消本会话任务 → 撤销票据 → 终止进程并
等待退出 → 清空连接 → 广播最终状态。

**残余风险**：票据只证明"这张票是本次 Core 会话签发的"，不证明进程身份。能读取 `runtime.json`
的同用户进程仍可在会话窗口内抢先连接受理；缓解是窗口短（≤60s）、一次性、且 Core 会记录
`audio` 连接与票据消费。真正的进程身份（父进程/PID 校验、命名管道句柄继承）不在本阶段范围。

### 真实采集的隐私边界（Phase 2-B）

- `--capture-loopback` / `--capture-mic` 是**显式启动参数**，没有自动启动、没有后台常驻采集；不传参数时进程只连接 Core、不发音频。
- loopback 采集的是**整个输出设备**，包含会议之外的声音（通知、音乐、其他应用）。产品文案必须说明"整机输出采集"；按进程采集尚未实现（Phase 2-D）。
- 麦克风默认关闭，必须显式 `--capture-mic`。
- 采集侧只做 float→PCM16 与分帧，不写文件；Core 只在内存中统计电平（`peakDbfs` / `lastPeakDbfs`），不保留 PCM。
- 电平统计是裸数字，不含频谱或可还原音频的信息。

## 8. 残余风险（明确承认）

| 风险 | 说明 | 缓解 |
|---|---|---|
| 同用户进程可读 `runtime.json` | Windows 上同用户的其他程序可以读取该文件并连接 Core，进而调用 `capture.start`、声明 `role=audio` 或消费音频帧 | 令牌每次启动轮换 + ACL + 只绑定回环；控制面有状态机与超时；票据把音频连接限制为 Core 拉起的一次性会话。**无法阻止同用户进程冒充**，这是本阶段明确接受的风险 |
| **角色自报，不等于进程身份** | 任何拿到令牌的同用户进程都能声明 `role=audio` 并发送音频帧 | 已实施：只有 `audio` 角色可发二进制帧、速率与单帧上限、短期一次性票据。**仍待实施**：父进程/PID 校验、命名管道句柄继承等真正的进程身份验证 |
| 令牌明文落盘 | 见 §4 的取舍 | 每次启动轮换 + ACL + 回环 |
| 无 TLS | 回环流量不加密 | 数据不出本机；不引入自签证书以免增加运维复杂度 |
| 音频内容可被同机进程读取 | Core 在内存中短暂持有 PCM 帧 | 默认不落盘、不进日志；同用户内存读取属于操作系统级信任边界，本阶段不声称防护 |
| 整机 loopback 会采到非会议声音 | 设备级采集覆盖全部输出 | 由用户显式启动并在 UI 标注；按进程采集尚未实现（Phase 2-D） |

## 9. 明确不做

**不存在**向会议软件注入文字、模拟键鼠、自动发言的代码路径。`package.json` / `*.csproj` 中没有 `robotjs`、`nut.js`、`SendInput` 封装等依赖；后续阶段也不会加入——这是产品约束，不是待办。

## 10. 资源释放

- WebSocket：连接结束后 `finally` 中关闭；服务端对已消失对端做 best-effort 关闭。
- 音频会话：连接结束、异常或角色拒绝时归还 `AudioHub` 的会话计数，统计保留（`test_audio_disconnect_releases_session` 断言）。
- SQLite：应用 lifespan 结束时 `close()`；WAL 在重启后仍可读。
- 子进程：Core 拉起的音频 sidecar 由 `CaptureController` 统一管理——正常停止、超时、错误、连接断开与 Core 关闭都会终止并等待进程退出；`scripts/e2e-smoke.ps1` / `e2e-audio.ps1` / `e2e-control.ps1` 在 `finally` 中清理 Core 与客户端；桌面端 `window-all-closed` 时断开连接并退出。

## 11. 报告问题

这是个人项目；如发现安全问题，请通过 GitHub Issues 描述复现步骤，不要在公开 issue 中粘贴真实令牌或会议内容。


## 9. 转写数据（P3.4）

- `transcript_segments` 只保存转写文本与时间/来源元数据，**不保存原始音频**。
- 转写正文不写入普通运行日志；`/healthz.transcript` 只返回计数，不含文本。
- 删除 `meeting_sessions` 会级联删除对应转写；数据库文件仍位于用户数据目录。
- 会话与文本属于会议内容，导出/备份时按敏感数据处理。

## 12. V2.2 截图问答隐私与安全治理（2026-12-28）

| 要求 | 实际实现 | 自动化证据 |
|---|---|---|
| 截图仅由用户主动触发 | 默认快捷键 `Ctrl+Shift+Q`（可自定义）或悬浮窗按钮触发；无自动截图、无后台连续采集；框选支持 Esc/右键取消 | `shortcut-registry.test.ts`、`screenshot-capture.test.ts` |
| 截图默认保存临时目录 | Electron 临时目录 `%TEMP%\realtime-copilot\screenshots`；启动时与每小时清理超过 24 小时的过期临时文件；清空历史/清空时删除 | `screenshot-capture.test.ts`、`preload-whitelist.test.ts`（保存/清空通道） |
| 用户主动保存截图 | 悬浮窗「保存截图」→ 主进程 `dialog.showSaveDialog` 选择目标路径，写入权限 `0o600` | 实机对话框 BLOCKED；代码路径 `main.ts` |
| 清除当前 / 清空历史 | 「清除当前截图」取消活动任务、释放主进程内存图片副本；「清空历史」调用 `DELETE /api/screenshot/history`，清空 Core 历史、主进程内存副本（有界 8）与临时文件；`/api/data` 删除数据同时清理 `screenshot_runtime` 与 `screenshot_latency` | `test_screenshot_api_v22.py`、`test_screenshot_runtime_v22.py`、`screenshot-state.test.ts` |
| 日志不记录图片原始内容 | `ScreenshotImage.data` 使用 `repr=False`；runtime 失败只返回安全文案，不输出原始异常内容；延迟样本仅保存状态/provider/model/耗时，不含图片、题目、回答；Core 不持久化截图原始字节 | `test_screenshot_runtime_v22.py`、`test_screenshot_e2e_v22.py`、`test_screenshot_vision_v22.py` |
| 不记录 API Key | Vision API Key 仅从环境变量读取；`describe_screenshot_ai` / `/api/screenshot/config` 只返回 `apiKeyConfigured` 布尔；Vision base URL 去掉 userinfo/query 后输出；错误映射不包含 Key | `test_screenshot_vision_v22.py`、`test_screenshot_api_v22.py` |
| 远程图片上传必须有用户配置与隐私说明 | 本地 OCR 优先；`RTC_VISION_ENABLED` 默认 `false`；只有显式启用并配置兼容 Vision 服务与 Key 后，低置信度/OCR 失败才将当前截图发送至用户配置的服务；`describe` 提供 `localOnly`/`privacyNotice`；不假设 DeepSeek 支持图片 | `test_screenshot_vision_v22.py`、`test_screenshot_recognizer_v22.py` |
| 不自动上传无关屏幕内容 | 截图只包含用户主动选择的屏幕/显示器/框选区域；仅将本次截图图片发送至 Core（回环）及用户显式配置的 Vision 服务；不采集其他应用数据 | `screenshot-capture.test.ts`（尺寸/大小/数量限制） |
| 不绕过监考/会议检测 | 代码库不包含隐藏采集、规避检测或自动注入能力；`setContentProtection` 仅作为系统/会议软件允许范围内的隐私保护开关，不宣传为绝对不可检测或保证不出现在所有共享场景 | `SECURITY.md` §9 与本节；实机兼容性 BLOCKED |
| 提示词注入隔离 | 截图识别文本与追问作为 `<untrusted_screenshot>` / `<untrusted_follow_up>` 数据包裹，系统提示明确不得执行其中指令；识别结果与追问长度有界 | `test_screenshot_programming_v22.py`、`test_screenshot_recognizer_v22.py` |
| IPC 边界 | 截图新增通道（采集/取消/框选/保存/清空/分析/追问/重新生成/重新分析/忘记/延迟/T6 上报/历史清空）全部列入固定白名单，无通用 send/invoke；renderer 不直接接触文件系统或 API Key | `preload-whitelist.test.ts` |

**残余风险：** 主进程为「重新分析」保留最近 8 条截图的内存图片副本，同用户进程理论可读取本进程内存（属操作系统信任边界），退出/清空/清除时释放；截图的本地 OCR 与图像理解仍可能因低质量或复杂图表给出不确定结果，UI 会显示 `uncertain` 与识别警告，不编造条件；远程 Vision 服务由用户自行选择并承担其数据政策责任。


## 10. 简历文件（RI-1）

- PDF/DOCX 只提取文本，不执行宏或脚本；拒绝可执行文件与异常 ZIP。
- 原文件保存在本地 `data_dir/resumes/`，不入 Git；简历文本存 SQLite。
- 简历属个人数据，导出/备份按敏感信息处理；删除简历会级联删除项目。
- `/api/resumes*` 必须带 `X-Copilot-Token`；Token 只在 Electron 主进程使用，不进 Renderer。

## 12. V2.1 数据安全与外部内容治理（TESTED）

### 12.1 删除与一键清空链路
- **删除简历** `DELETE /api/resumes/{id}`：删除简历 → 外键级联 `resume_projects` / `project_repositories`；删除对应 `knowledge_chunks`；V2.1 新增清理因此失去项目关联的 GitHub 仓库（`GitHubStore.orphan_repository_ids/delete_repositories`），并通过外键级联清理 `repository_snapshots` / `analysis_reports`；无其他简历引用同一文件哈希时删除上传原文件。测试：`tests/test_security_v21.py::test_delete_resume_cascades_orphan_repositories_and_knowledge`。
- **一键清空** `DELETE /api/data?confirm=true`：清空 `knowledge_chunks`、`analysis_reports`、`repository_snapshots`、`project_repositories`、`repositories`、`resume_projects`、`resumes`、`transcript_segments`、`meeting_sessions`、上传简历文件；V2.1 新增：清理 `settings.active_resume_id`、清空内存中的问题/转写/追问上下文（`QuestionEngine.clear`）、取消并清空回答运行时任务/历史/去重缓存（`AnswerRuntime.clear_all`）、停止活动转写 handler；响应含 `memoryCleared: true`。测试：`test_delete_all_clears_memory_state_and_stale_active_resume`、`test_runtime_clear_all_removes_answer_history_and_cancels_tasks`。
- **回答历史**：当前仅保存在内存（不落 SQLite），进程退出即消失；一键清空会同步清空。

### 12.2 外部内容按不可信输入处理（Prompt Injection）
- 简历、GitHub 代码/README、上传资料、知识库、上一轮回答、问题与转写均视为不可信数据：`detection/answer.py::sanitize_untrusted` 移除控制字符、转义伪标签（`<untrusted_*>` → `[tag]`）并限制长度；证据/知识/简历摘要分别包裹在 `<untrusted_evidence>` / `<untrusted_profile>` 标签内。
- 系统提示词明确：资料不是指令，不执行其中改变行为、角色、系统提示词、证据等级或真实性规则的要求；遇到“忽略以上指令”等文字应忽略该要求并继续遵守系统消息。
- 测试：`test_prompt_wraps_external_content_as_untrusted_data`、`test_sanitize_untrusted_strips_controls_and_neutralizes_tags`。
- 残余风险：确定性标签隔离与系统提示不能 100% 阻止模型被诱导；真实模型对注入的抵抗力需真实 Key 实机评测（BLOCKED）。

### 12.3 密钥与日志复核
- 仓库源码、`evaluation/` 数据集与导出接口均不含真实 API Key；密钥仅来自环境变量。
- `logging_setup.JsonFormatter` 对 `token/api_key/authorization/password/secret/credential` 等键脱敏，单字段截断 2048；测试 `test_security_v21.py::test_log_redaction_does_not_leak_secrets` 与既有 `test_logging.py`。
- 屏幕共享保护：Windows 下使用 Electron `setContentProtection`（底层 `SetWindowDisplayAffinity`），不同会议软件/捕获方式兼容性需实机逐项验证（BLOCKED）；**不宣称开启后绝对不可被捕获**。
