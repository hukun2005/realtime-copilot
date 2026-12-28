# audio-capture

Windows 音频进程：连接 Core、采集音频（WASAPI）、把 20ms PCM16 帧以二进制消息发送出去。

## 已实现

- 配置解析（命令行 > 环境变量 > `runtime.json` > `appsettings.json`）
- 连接 Core 的 WebSocket、发送 `hello`、等待 `system.ready`
- 应答 `ping`（回显 nonce）
- 识别断线、空闲超时、Core 主动关闭
- Ctrl+C 优雅关闭（发送 Close 帧并释放 socket）
- JSON Lines 日志（stdout）
- 设备枚举：`--list-devices` 输出 JSON（`id` / `friendlyName` / `flow`）
- **音频二进制帧**：`AudioFrameCodec` 序列化/校验（与 Python 错误码一致）
- **模拟源**：`SimulatedAudioSource` + `AudioStreamer`，`--simulate-audio --seconds=N --fps=50 --drop-every=500`
- **真实采集**（Phase 2-B）：
  - `WasapiCaptureSource`：`WasapiRecorderBuilder` 打开设备，`WAVE_FORMAT_EXTENSIBLE` 归一化后进缓冲
  - `AudioFramer`：跨回调残留字节累积，按 20ms 切帧，时间戳按帧数推进
  - `FrameStreamer`：采集事件 → 有界队列 → 顺序发送；队列满丢最旧帧
  - 立体声 → 单声道，任意采样率 → 16 kHz（`WdlResamplingSampleProvider`）
  - 采集泵按 50fps 限速，避免把缓冲区积压瞬间灌给 Core
- 麦克风采集：`--capture-mic`（默认关闭）
- **音频发现（V2.2）**：
  - `--scan-audio` 输出一次性 JSON 快照：全部 Render/Capture 端点（id、名称、状态、默认标记、可用性、格式、lastSeenAt）、运行中应用/音频会话映射（`IAudioSessionControl2` PID、状态、`ISimpleAudioVolume`、`IAudioMeterInformation` 峰值）、进程树信息、腾讯会议识别结果（多维证据评分，状态 `NOT_FOUND/APP_FOUND/SESSION_FOUND/AUDIO_ACTIVE/CAPTURE_AVAILABLE`）与浏览器级归并、`processLoopback` 支持探测。
  - `AudioDeviceWatcher`：`IMMNotificationClient` 设备添加/移除/默认变化事件 + 250ms 防抖；控制模式中用于设备失效/默认设备恢复。
- **进程级 loopback（V2.2）**：
  - `ProcessLoopbackCaptureSource` 使用 NAudio `WasapiRecorderBuilder.WithProcessLoopback` + `BuildAsync()` 真实采集目标 PID 进程树（包含/排除子进程）；复用现有重采样/PCM16/16kHz/Mono/20ms 分帧/FrameStreamer。
  - 控制模式：`capture.start` 的 `loopback.mode=process` + `processId` + `includeProcessTree`；启动失败或运行中失败（如目标进程退出 `process_exited`）在 `allowFallback=true` 时自动回退系统回环，`audio.status` 上报可选 `captureSource`/`fallback` 元数据。
  - 独立诊断：`--probe-process-audio <pid> [--probe-seconds=4]`、`--capture-process=<pid> [--exclude-process-tree]`。
- **Windows 兼容性**：进程级 loopback 需要 Windows 10 Build 20348+（`ProcessLoopbackProbe.DetectSupport()` 判断）；不支持时返回明确 `reason`，由 Core 按策略使用系统回环或报错，不伪装成功。

## 未实现 / 未验证

- 真实腾讯会议会议语音的进程级采集（Level 4）尚未验证；进程发现成功不等于音频采集成功。
- 真实耳机/蓝牙热插拔与默认设备切换的实机逐项验证未执行（事件监听与默认设备恢复逻辑已实现并有单测）。
- 低频静音时不产生回调（系统回环无活动流时可能无帧；静音长稳需保持一个真实 WASAPI 输出流）。
- 静音事件（只有 Core 侧电平统计）

## 运行

```bash
dotnet build services/audio-capture/AudioCapture.csproj -c Release

# 只连接、不发音频
dotnet services/audio-capture/bin/Release/net10.0/audio-capture.dll

# 模拟音频（无需声卡，CI 使用）
dotnet ... --simulate-audio --seconds=60 --drop-every=500

# 真实采集：系统输出，可选麦克风
dotnet ... --capture-loopback --seconds=60
dotnet ... --capture-loopback --capture-mic --seconds=60

# 指定端点 / 列出端点
dotnet ... --capture-loopback --capture-device={0.0.0.00000000}.{guid}
dotnet ... --list-devices

# 音频发现（设备/应用会话/腾讯会议/进程级支持探测）
dotnet ... --scan-audio

# 进程级采集诊断/独立采集（Windows 10 build 20348+）
dotnet ... --probe-process-audio <pid> --probe-seconds=4
dotnet ... --capture-process=<pid> [--exclude-process-tree] --seconds=10
```

优先从 `runtime.json` 取地址与令牌；也可以显式指定：

```bash
dotnet ... --ws-url=ws://127.0.0.1:5000/ws/v1/events --token=<64 hex>
```

非回环地址、非 `ws://`、过短令牌都会在启动期被拒绝。

## 已知环境差异

用 `WithDevice(默认端点)` 打开 loopback 时，本机曾出现"其他进程播放被采成静音"；现在默认交给 builder 解析端点，显式指定端点前会先修复枚举器生命周期（枚举器必须活到设备使用结束）。跨机器行为需在目标机上用 `scripts/capture-smoke.ps1` 复测。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 正常退出 / Ctrl+C / 模拟结束 |
| 2 | 配置非法，或平台不支持采集 |
| 3 | 无法连接 Core（拒绝、超时、鉴权失败） |
| 4 | 连接异常结束、发送失败或采集中断 |
