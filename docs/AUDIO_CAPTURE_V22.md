# RealTime Copilot V2.2 音频采集专项（Windows 应用音频发现 / 腾讯会议识别 / 进程级采集）

> 更新：2026-12-28。本专项在现有 Electron + Vue3 + Python Core + C#/NAudio 音频链路上增量升级，未推倒重写、未修改二进制音频帧协议、未破坏 ASR / DeepSeek 回答链路。
> 状态口径与 [PROJECT_STATUS.md](PROJECT_STATUS.md) 一致：`IMPLEMENTED ≠ TESTED ≠ VERIFIED`；**真实腾讯会议会议语音（Level 4）未执行，不得宣称腾讯会议自动采集正式完成**。

## 1. 原有音频能力审计（基于代码与测试，不基于 README 推断）

| 能力 | 审计前状态 | 代码位置 | 本次处理 |
|---|---|---|---|
| 麦克风采集 | 已实现真实 WASAPI capture（`--capture-mic` / `mic.enabled`），默认关闭 | `services/audio-capture/src/Capture/WasapiCaptureSource.cs`、`Control/CaptureControl.cs` | 保留；未改默认行为 |
| 系统回环采集（默认播放设备） | 已实现真实 WASAPI loopback；重采样、PCM16、16kHz、Mono、20ms 分帧、sequence/时间戳 | `WasapiCaptureSource.cs`、`src/Audio/AudioFramer.cs`、`FrameStreamer.cs` | 保留并重点回归（真实 E2E + 30 分钟长稳） |
| 设备自动发现 | 仅有简化 `--list-devices`（id/friendlyName/flow）与采集时 `DeviceCatalog.Resolve`；缺少默认标记、状态、可用性、格式、热插拔监听 | `src/Capture/DeviceCatalog.cs`、`Program.cs` | 升级为完整设备模型 + `AudioDeviceWatcher`；保留旧 `List/Resolve` |
| 应用进程发现 | 无；仅能按设备采集 | — | 新增 `ProcessInspector`、`AudioSessionCollector`、`AudioDiscovery`、Core `AudioDiscoveryService` |
| 腾讯会议识别 | 无 | — | 新增 `TencentMeetingDetector` + 状态叠加（见第 3 节） |
| 进程级音频采集 | 仅 `ProcessLoopbackProbe` 探测占位，无真实采集 | `src/Capture/ProcessLoopbackProbe.cs` | 新增真实 `ProcessLoopbackCaptureSource`（NAudio `WithProcessLoopback` + `BuildAsync`）与 `--probe-process-audio` / `--capture-process` |
| 音频源切换 | 无；每次 `capture.start/stop` 只按 payload 启动单一 sidecar | `services/copilot-core/src/copilot_core/capture/controller.py` | 新增 `AudioSourceManager`、策略计划、`/api/audio/switch`、`restart`、去重与 generation 隔离 |
| 自动回退 | 无 | — | sidecar 内进程级失败自动回退系统回环；Core 记录 fallback 元数据与历史；回退失败显式报错 |
| ASR 音频输入 | 二进制帧经 `AudioHub` 进入 VAD/ASR；帧头 `source=0`（loopback） | `services/copilot-core/src/copilot_core/audio/*`、`ws/*` | 未改帧格式；通过 `audio.status` 可选元数据携带 `captureSource`/`fallback` |

审计明确区分：审计前“进程级 loopback”只有能力探测，不是采集实现；本次新增真实实现并单独验证。

## 2. 架构与数据流

```
Windows Core Audio / Toolhelp32 / FileVersionInfo
        │
        ├─ audio-capture.exe --scan-audio ──► 设备 / 应用会话 / 腾讯会议状态 JSON（stdout，一次性子进程）
        │                                               │
        │                                               ▼
        │                                   Core AudioDiscoveryService（TTL 缓存、并发合并、
        │                                   截断、失败保留 stale、不伪造）
        │                                               │
        ▼                                               ▼
AudioControl（常驻 sidecar）  ◄── CaptureController + AudioSourceManager（策略/计划/回退/去重）
  ├─ WasapiCaptureSource(loopback/mic)                          │
  └─ ProcessLoopbackCaptureSource(process tree)                 ▼
        │  PCM16/16kHz/Mono/20ms 帧（协议不变）        audio.status（可选 captureSource/fallback）
        ▼                                                       ▼
Core AudioHub / VAD / ASR / AnswerRuntime             Electron UI 音频来源管理区
```

- **发现**：Core 通过 `sidecar_command + ["--scan-audio"]` 启动一次性扫描，默认 TTL 3s，并发 `scan()` 合并为一次调用；输出经 `_sanitize_snapshot` 截断（设备 ≤64、应用 ≤256、会话 ≤512、腾讯进程 ≤64、文本 ≤512、warnings ≤20）。扫描失败时，若存在上次成功结果则保留并标记 `discovery.stale=true` 与错误；否则返回 `supported=false`、腾讯状态 `UNKNOWN` 与明确 `failureCode`。
- **策略**：`AudioSourceManager` 支持 `auto` / `loopback_only` / `prefer_tencent_meeting` / `manual_app` / `manual_device`；显式 `capture.start` payload 的 `loopback.deviceId` / `loopback.processId` 可覆盖策略。`select()` 只保存选择并校验，不自动重启采集；`/api/audio/switch` 才执行停止旧会话 → 按新计划启动。
- **采集模式**：系统回环（默认播放设备）、进程级（目标 PID + 进程树，`includeProcessTree` 默认 true）、手动指定应用/设备；浏览器只能标记为 `browser_level`。
- **生命周期**：`CaptureController` 的 `_lifecycle_lock` 串行 start/stop/restart；generation 隔离迟到状态；sidecar 内 `CaptureControl` 的 `_gate` 串行 start/stop/fallback/recovery/device check；任何时刻仅一个活动采集任务。停止/切换释放 `FrameStreamer`、CancellationToken、设备事件监听并退出旧 sidecar。
- **协议**：以 `packages/protocol/schema/events.v1.json` 为事实源，**向后兼容扩展**（没有新增独立事件类型，也没有升协议版本）：
  - `audio.status` 新增可选 `captureSource`（`sourceId/sourceType/captureMode/timestamp/status`，可选 `processId/processName/deviceId/deviceName`）与 `fallback`（`used/fromMode/toMode/reason/code`，可选 `targetSourceId`）；
  - `LoopbackOptions` 新增可选 `mode: loopback|process|null`、`includeProcessTree`；
  - `CaptureStartPayload` 新增可选 `allowFallback`。
  - **设计取舍**：需求中建议的 `audio.sources.discovered` 等独立事件未逐一新增，而是通过 `audio.status` 可选元数据 + 鉴权 HTTP API（`/api/audio/sources|scan|select|status|switch`）承载；避免扩大事件面并保持旧客户端/旧 sidecar 兼容。所有 IPC 仍只传可序列化纯 JSON，COM 对象不跨进程；Electron preload 白名单内联在 `preload.ts`（sandbox 安全），无通用 `send/invoke`。
- **UI**：在既有 `App.vue` 的“总览”采集区升级，不重做整套产品；显示当前来源/模式/设备或进程/运行状态/实时音量条（dBFS）/最近收到音频时间/错误/回退；提供扫描、重新扫描、自动/手动选择、允许回退、应用策略、切换模式、开始/停止、诊断 JSON 与隐私范围说明。

## 3. 腾讯会议识别（发现 ≠ 采集）

`services/audio-capture/src/Capture/TencentMeetingDetector.cs` 综合多维证据，不依赖窗口标题，也不把单一进程名写死：

- 进程名信号：`wemeetapp` / `wemeet` / `tencentmeeting` / `tencentmeetinghelper` / `txmeeting` / `txmeetinghelper` 等；
- 可执行路径信号：`\tencent\wemeet\`、`\tencent\tencentmeeting\`、`\tencent\meeting\`；
- 文件产品信息：`FileVersionInfo.ProductName` 为“腾讯会议 / Tencent Meeting / WeMeet”；
- 进程父子关系：Toolhelp32 构建进程树，选中根进程并映射子进程；
- 音频会话：`AudioSessionCollector` 遍历活动 Render 端点，读取 `IAudioSessionControl2` PID、状态、`ISimpleAudioVolume`、`IAudioMeterInformation` 峰值（峰值 > 0.0005 视为正在产生声音）。

评分 ≥2 判定匹配，≥4 为 high confidence；仅进程名匹配不会自动判 high（有单测覆盖）。发现阶段状态：`NOT_FOUND`、`APP_FOUND`、`SESSION_FOUND`、`AUDIO_ACTIVE`、`CAPTURE_AVAILABLE`（扫描不可用时 `UNKNOWN`）。Core 在采集状态上叠加：`CAPTURING`（仅 sidecar 确认 capturing 且采集源匹配腾讯进程）、`DATA_RECEIVED`（`framesReceived > 0` 且 `dataReceived`）、`FAILED`（带 `failureCode`/`failureReason`）。`starting` 阶段不会显示为已启动采集。

**浏览器会议**：若腾讯会议通过浏览器运行，关联会话归属浏览器根进程并标记 `sourceType=browser_level` 与 `BROWSER_LEVEL_NOTE`；UI 显示“浏览器级音频”，不会伪装成腾讯会议独立音频。

**Level 3 真实发现证据（非会议语音）**：本机 Windows build 26300，真实安装 `C:\Program Files\Tencent\WeMeet\WeMeetApp.exe`（v3.46.11.413，产品名“腾讯会议”）。`scripts/e2e-audio-sources.ps1 -TestWeMeetDiscovery` 真实启动客户端后扫描得到 `state=APP_FOUND`、`appFound=true`、发现腾讯进程，测试后已关闭进程；未启动/未入会时得到 `NOT_FOUND`。**这只证明进程发现，不证明会议音频采集。**

## 4. 进程级音频采集与 Windows 兼容性

- 实现位置：`services/audio-capture/src/Capture/WasapiCaptureSource.cs` 中 `ProcessLoopbackCaptureSource`，使用 naudio 3.3 `WasapiRecorderBuilder.WithProcessLoopback(pid, ProcessLoopbackMode.IncludeTargetProcessTree/ExcludeTargetProcessTree)` 并通过 **`await builder.BuildAsync()`** 异步激活 `ActivateAudioInterfaceAsync`；复用现有重采样/单声道/PCM16/20ms 分帧/FrameStreamer，不重复造转换链路。
- 目标进程退出监控：500ms 轮询 + 启动时间校验防 PID 复用；目标退出时 `ReportFailure("process_exited")`；`CaptureControl` 在 `allowFallback=true` 且此前未回退时自动释放进程级会话并启动系统回环，`audio.status` 上报 `fallback{fromMode=process,toMode=loopback,reason,code}`；Core 补 `targetSourceId` 用于腾讯会议失败展示，并在首次运行中回退时**重置帧基线**（回退前的帧不冒充新回环已收到有效音频，`dataReceived` 仅在回退后收到新帧才为 true）；回退本身失败则上报 `fallback_failed`，不伪装成功。
- 输出质量与系统回环一致：PCM16、16kHz、Mono、20ms 帧、连续 sequence、毫秒时间戳、帧级电平、来源标识；帧头 `source` 仍为 `0`（loopback），采集模式由 `captureSource.captureMode` 区分。
- **兼容性判断**：
  - Microsoft `AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK` 最小客户端为 Windows 10 Build **20348**（Windows Server 2022 / Windows 11 同代及以上）；`ProcessLoopbackProbe.DetectSupport()` 以 `Environment.OSVersion.Version.Build >= 20348` 且 API 探测可用判断；不满足时返回 `supported=false`、`reason=windows_build_too_old`（或 API 不可用原因）。
  - NAudio 3.3 分析器要求 Windows 10 19041+，因此在构造 builder 的方法内加 `OperatingSystem.IsWindowsVersionAtLeast(10, 0, 19041)` guard（仅用于满足平台注解/编译检查，**实际进程级支持仍以 20348 探测为准**）。
  - 低于 20348：`auto` 自动使用系统回环；`manual_app` 可按 `allowFallback` 回退系统回环或报 `process_loopback_unsupported`；`prefer_tencent_meeting` 无法回退时显式报 `tencent_meeting_not_available`/`process_loopback_unsupported`；不会用不可运行的占位代码冒充支持。
  - 本机 build 26300 实测 `processLoopback.supported=true`；**未在低于 20348 的 Windows 上实机验证**（NOT_RUN）。

## 5. 采集策略与回退行为

| 策略 | 计划 | 失败/不可用行为 |
|---|---|---|
| `auto` | 腾讯会议存在会话且 `sessionFound/audioActive` + `captureAvailable` + 系统支持进程级时优先进程级（`tencent:<pid>`）；否则系统回环 | 进程级启动/运行失败且允许回退 → 系统回环并记录 `fromMode=process,toMode=loopback`；不会将“未使用腾讯会议”当失败 |
| `prefer_tencent_meeting` | 条件满足时进程级 | 不满足时默认回退回系统回环并带 `pre_fallback{code=tencent_meeting_not_available,...}`；`allowFallback=false` 时报错（不重启 sidecar 执行无效采集） |
| `manual_app` | 按 `sourceId`/`processId`（优先 sourceId）选择应用进程树，浏览器为 `browser_level` | 应用不存在/退出/不支持进程级：按 `allowFallback` 回退系统回环（记录 `selected_source_not_found` / `process_loopback_unsupported`）或显式报错 |
| `manual_device` | 指定播放设备系统回环（不静默换设备） | 设备无效/不可用直接报 `device_not_found`；显式设备消失由 sidecar 上报 `device_lost` |
| `loopback_only` | 始终系统回环 | 不受腾讯会议发现影响 |

真实 Windows E2E（`scripts/e2e-audio-sources.ps1`，本机 build 26300，真实 Core + 真实 sidecar + 真实 WASAPI + tone-player）：手动应用进程级采集 → 目标进程被结束 → 自动回退系统回环并收到可听帧 → 显式切换 `loopback_only`（旧 sidecar 退出、新 sidecar 单独运行、generation 递增）→ 停止采集后状态 `idle` 且 sidecar 退出。实际结果见第 7 节。

## 6. 测试矩阵（Level 1–4 严格区分）

### Level 1：单元测试

- C#：`AudioDiscoveryTests`（设备模型、进程树、音频会话映射、腾讯会议评分/根进程/浏览器归并、状态计算）、`ProcessLoopbackCaptureSourceTests`（缺少 PID/不支持错误码、元数据序列化向后兼容）、`CaptureOptionsTests`、`FrameStreamerTests`、`ControlProtocolTests` 等。
- Core：`test_audio_discovery.py`（成功解析/缓存/强制刷新/并发合并/非 Windows/空命令/非零退出/非法 JSON/超时/过大输出/失败保留 stale/截断）、`test_audio_source_manager.py`（五种策略、手动校验、腾讯各状态叠加、浏览器级、回退历史去重与有界 20、不触发扫描）、`test_capture_source_manager.py`（计划下发、SourcePlanError 上报、元数据更新、进程退出错误、运行时 fallback、并发 start 去重、restart 清理旧会话、generation）、`test_audio_api_v22.py`（鉴权、缓存/刷新、错误映射 400/404、switch 停旧启新、失败不重启）。
- 协议：`pnpm -C packages/protocol test` 覆盖 schema/生成一致性与向后兼容。
- Electron：`apps/desktop/tests/audio-helpers.test.ts`（电平、dBFS、时钟、腾讯状态/采集状态标签、隐私范围描述：系统回环/腾讯进程/浏览器级/未采集）；`preload-whitelist.test.ts` 断言 5 个新通道在 preload 与主进程双向一致。

### Level 2：集成测试

- Core FastAPI `TestClient` + 注入 fake sidecar 输出/HTTP 客户端：`/api/audio/sources|scan|select|status|switch` 全链路、错误映射、采集切换不重复启动。
- Core `CaptureController` + `AudioSourceManager` + `CaptureControl` 协议事件测试（启动选项、元数据、fallback、错误与停止）。
- 自动化命令（CI）：
  - `.venv\Scripts\python.exe -m pytest -q services/copilot-core/tests`
  - `dotnet test services/audio-capture/tests/AudioCapture.Tests.csproj -c Release --nologo`
  - `pnpm -C packages/protocol test`
  - `pnpm -C apps/desktop test`
  - `pnpm -C apps/desktop run typecheck` / `pnpm -C apps/desktop build`
  - `.venv\Scripts\python.exe -m ruff check services/copilot-core/src services/copilot-core/tests packages/protocol/python`

### Level 3：Windows 实机测试（真实设备/真实 WASAPI/真实进程）

- `scripts/e2e-audio-sources.ps1`（真实设备发现、真实应用会话发现、真实进程级 tone-player 采集、真实进程退出回退、显式切回系统回环、旧 sidecar 退出、停止释放）。可选 `-TestWeMeetDiscovery` 真实启动腾讯会议客户端验证发现状态。
- `scripts/audio-soak.ps1`（真实 Core + 真实 sidecar + 静音 tone-player 维持真实 WASAPI 流，采样帧/丢帧/重复/非法/内存/CPU/中断/资源释放）：30 分钟结果见第 7 节；60 分钟未执行。

### Level 4：腾讯会议实机会议语音测试（**未执行 / BLOCKED**）

需要人工登录腾讯会议、进入真实会议、参会者/回放语音通过腾讯会议输出、选择扬声器/耳机并核对采集帧与识别内容。本次自动化环境无法登录/加入会议，**Level 4 未完成，因此腾讯会议音频自动采集不得标记为正式完成**。人工验收步骤见第 9 节。

### 测试场景对照

| 场景 | 实际结果 |
|---|---|
| 无腾讯会议 | PASS（真实扫描 `NOT_FOUND`） |
| 腾讯会议启动 | PASS（Level 3 真实启动，发现 `APP_FOUND` 与进程，未入会无会话） |
| 腾讯会议进入会议 | NOT_RUN（Level 4，需登录/入会） |
| 腾讯会议有人说话 | NOT_RUN（Level 4，需真实会议语音；自动化仅用 tone-player 验证进程级采集质量） |
| 腾讯会议切换耳机 | NOT_RUN（Level 4/人工；通用 `AudioDeviceWatcher` 与默认设备恢复逻辑有单测/代码实现） |
| 腾讯会议退出 | NOT_RUN（Level 4 专测；通用目标进程退出自动回退已用真实 tone-player 进程 PASS） |
| 进程级采集失败 | PASS（真实目标退出触发回退；不支持/无 PID 错误码有单测） |
| 系统回环启动 | PASS（真实 E2E + 30 分钟静音真实流长稳） |
| 进程级切换回环 | PASS（真实 E2E，旧 sidecar 确认退出） |
| 快速重复启动 | PASS（并发 start 单测仅 1 个 sidecar；API 快速 switch 旧 sidecar 终止） |
| 30 分钟采集 | PASS（真实 WASAPI 系统回环，见 `docs/reports/audio-soak-30m-loopback.json`） |
| 60 分钟采集 | NOT_RUN（未执行，不宣称通过） |
| 设备热插拔（耳机/蓝牙/默认设备切换） | NOT_RUN（实机人工操作未执行；代码与单测覆盖默认设备恢复/显式设备丢失上报） |

## 7. 自动化与真实 Windows 测试结果

实际测试数量与逐项证据见 [PROJECT_STATUS.md](PROJECT_STATUS.md) 第 2/7.4 节；本节记录音频专项真实环境数据：

- **真实设备/应用发现**：本机 build 26300，`--scan-audio` 实测发现 13 个端点（含默认播放设备）、2 个应用会话，`durationMs=250 ms`（含 sidecar 扫描耗时，冷启动含 dotnet 启动约 260 ms），`processLoopback.supported=true`；输出经截断与 JSON 校验。实际端点数量随本机设备变化，不作为固定值。
- **真实进程级 loopback（Level 3）**：`--probe-process-audio <tone-player pid>` 4 秒收到约 199 帧、198 个有声帧（peak ≈ -10.45 dBFS、rms ≈ -13.51 dBFS）；同时另一进程播放 tone 时采集无关 powershell 进程 3 秒收到 149 帧、0 个有声帧（-120 dBFS），证明进程隔离有效。真实 E2E 中进程级采集 28 帧、peak -10.5 dBFS。
- **真实 API 切换与回退**：`scripts/e2e-audio-sources.ps1` PASS（输出见 `docs/reports/e2e-audio-sources-20261228.txt`）：发现真实设备 13 个/应用 2 个 → 手动应用进程级采集收到可听帧（28 帧，peak -10.5 dBFS，`sourceType=process_loopback`）→ 结束目标进程后回退系统回环并在重置帧基线后收到新的可听帧（20 帧，peak -10.5 dBFS；`fallback.used=true, fromMode=process, toMode=loopback, code=process_exited`，记录 `fallbackHistory`）→ 显式切换 `loopback_only`（新 sidecar PID 不同、旧 sidecar 退出、`generation` 由 1→2，收到 13 帧系统回环）→ 停止后 `state=idle` 且 sidecar 退出。
- **腾讯会议发现（Level 3 部分）**：`scripts/e2e-audio-sources.ps1 -TestWeMeetDiscovery` 真实启动 `WeMeetApp.exe`（客户端 v3.46.11.413）时，扫描状态 `APP_FOUND`、`appFound=true`、含进程信息、`sessionFound=false`；另一次运行检测到已运行的腾讯会议并同样得到 `APP_FOUND`（未错误关闭已存在实例）。**不是 Level 4，不代表能采集腾讯会议会议音频。**
- **30 分钟真实长稳**：`scripts/audio-soak.ps1 -Minutes 30`（真实系统回环 + 真实静音 WASAPI 流，`simulated=false`）PASS，报告 `docs/reports/audio-soak-30m-loopback.json`：运行 1801.0 s，60 个采样点，`framesReceived=totalFrames=90018`（≈50 fps），`gaps/duplicates/invalid/tooLarge/rateLimited/timestampRegressions/dropped` 全部为 0，中断 0 次，失败采样请求 0 次，平均 lastPeakDbfs=-108.81 dBFS（静音流）；Core 内存 77.36→39.0 MB（峰值 77.69 MB）、sidecar 内存 64.3→61.96 MB（峰值 69.41 MB）；Core CPU 20.17 s、sidecar CPU 25.55 s / 30 分钟；停止后 `captureIdleAfterStop=true`、`sidecarExitedAfterStop=true`。
- **资源释放**：E2E 与长稳脚本在停止采集后断言 `state=idle` 且旧 sidecar PID 不再存在；切换时断言旧 sidecar 退出、新 sidecar PID 不同。
- **性能与轮询**：UI 仅在总览页、窗口可见、Core 已连接时以 600ms 轮询 `/api/audio/status`（轻量、不触发扫描），以 5s 轮询发现快照（Core TTL 3s、并发合并）；手动“扫描 / 重新扫描”强制刷新。未使用事件通知以外的未授权高频 COM 轮询。

## 8. 隐私与安全

- 不进行隐藏式采集：开始采集只能由用户显式操作（UI“开始采集/切换采集模式”或调用受 `X-Copilot-Token` 保护的 Core API）；默认只采集 Windows 默认播放设备输出，除非用户选择手动应用/设备或进程级策略。
- UI 隐私区实时说明：当前采集的是整个系统输出 / 仅指定进程 / 浏览器级，还是未采集；音频通过本地 sidecar → Core 供 ASR 使用（是否发送到远程 ASR 取决于用户配置的 ASR Provider）；以及如何停止采集（UI 停止按钮/悬浮窗暂停/关闭采集）。
- 日志/诊断不记录音频 PCM 内容或 API Key；诊断 JSON 仅包含状态、进程/设备标识、计数与错误；不回传 COM 对象。`audio-scan`/`select`/`switch` 等 API 全部要求 token，不绕过 preload 白名单。
- 不实现绕过监考、规避会议方安全机制或隐瞒被禁止的 AI 辅助的功能；浏览器会议不会伪装成腾讯会议专用音频。

## 9. 故障排查与人工验收步骤

### 常见问题

| 现象 | 排查 |
|---|---|
| 音频发现失败 `discovery_unavailable` | 确认 Core 的 `RTC_CAPTURE_SIDECAR`/配置 `capture.sidecar_command` 指向已构建的 `audio-capture.dll` 与 `dotnet`；查看 Core 错误信息与 `POST /api/audio/scan` 返回 |
| 进程级采集不可用 | Windows 版本需 ≥10 build 20348；查看 `/api/audio/sources` 的 `processLoopback.reason`；不支持时使用系统回环或手动设备 |
| 腾讯会议只显示 `APP_FOUND` | 进程已发现但未发现音频会话：需实际进入会议并产生输出；若通过浏览器入会只会显示浏览器级音频 |
| 腾讯会议 `FAILED` | 查看 `tencentMeeting.failureCode/failureReason` 与 `fallbackHistory`；若无回退则检查 `allowFallback` 与策略 |
| 进程级采集没有声音/无帧 | 确认目标进程确实在播放输出且未被静音；进程树模式默认包含子进程；查看采集诊断中 `framesReceived/dataReceived/lastPeakDbfs` |
| 系统回环无帧 | 需要存在活动 WASAPI 输出流；静音长稳使用 `tone-player <seconds> 0` 维持真实流 |
| 采集停止后仍有进程 | 确认通过 Core 停止（`capture.stop` / API），不要直接杀 Core；停止后 `/api/audio/status` 应为 `idle`，诊断中旧 `sidecarPid` 应退出 |

### 腾讯会议 Level 4 人工验收步骤（完成前不得标记正式完成）

1. 启动 RealTime Copilot（Core + Electron）并打开总览；记录“未发现腾讯会议 / 未采集”。
2. 启动腾讯会议桌面客户端但不入会：点击“扫描 / 重新扫描”，确认 UI 显示 `APP_FOUND` 及进程证据、`sessionFound=false`。
3. 登录并进入测试会议（可用另一台设备加入播放测试语音），确认腾讯会议输出设备为当前扬声器/耳机；扫描后确认 `SESSION_FOUND`/`AUDIO_ACTIVE`、`captureAvailable=true`。
4. 选择策略“优先腾讯会议独立音频”或 `auto`，点击“切换采集模式”；确认 UI 显示进程级采集、来源为腾讯会议进程、实时音量变化、最近收到音频时间刷新，并核对 ASR 转写内容确为会议中声音而非本机其他应用。
5. 切换腾讯会议输出到耳机/其他播放设备，观察设备变化与采集是否恢复；退出腾讯会议，确认失败原因/停止状态明确且不伪装成功；重新启动并重新采集。
6. 重复“有人说话/无人说话/本地麦克风说话”场景，核对进程级采集只包含目标进程树音频；检查日志无完整音频内容与密钥。

## 10. 尚未完成 / 已知风险

- **Level 4 腾讯会议会议语音采集：未执行（BLOCKED）**。进程发现成功不等于独立音频采集成功；腾讯会议实际会议中的音频会话 PID/子进程结构、耳机输出、静音/切换、异常退出场景仍需人工按第 9 节验证。
- **60 分钟真实长稳：未执行**；30 分钟真实系统回环结果见报告。真实进程级 30/60 分钟长稳亦未单独运行（进程级已通过短时真实隔离与回退测试）。
- **真实多设备热插拔（耳机/蓝牙/默认设备切换）**：`AudioDeviceWatcher` + 默认设备 3 次恢复 + `device_lost` 上报有代码与逻辑测试，未在真实硬件上逐项操作验证。
- **低于 Windows 10 Build 20348 的实机**：按 API 契约与版本判断提供不支持原因与回退，未在旧系统实机运行。
- **Electron 实机 UI 视觉/交互验收**：`pnpm typecheck/build/test` 通过，但真实 Electron 窗口（多显示器/DPI/滚动/与旧 Core 兼容）未在本次自动化中逐项人工验收；Electron 与 Core 需重启后才能加载新 UI/新 API。
- **发现轮询成本**：每次未命中缓存会启动一次短命 `--scan-audio`（本机约 260ms）；TTL 3s + UI 5s 轮询下每次轮询会触发一次扫描，如果后续发现制造负载偏高，可优先扩展为常驻 sidecar 事件推送或调高 TTL/轮询间隔。
- **浏览器级隔离**：只能达到浏览器进程级，无法在进程 loopback 中精确隔离单个标签页；UI 明确标注为浏览器级音频。
- **依赖与合并顺序**：本专项 PR #71（preload sandbox 白名单修复）与 #72（发现能力）、#73（进程级采集/协议）、#74（本 PR：Core 来源管理与 Electron UI / 测试 / 文档）为依赖栈；按 #71 → #72 → #73 → #74 顺序审查合并。未自动合并 PR，未发布安装包。
