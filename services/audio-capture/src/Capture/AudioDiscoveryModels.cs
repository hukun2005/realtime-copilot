namespace RealtimeCopilot.AudioCapture.Capture;

/// <summary>端点的混音格式摘要。</summary>
public sealed record AudioFormatInfo(int SampleRate, int Channels, int BitsPerSample);

/// <summary>统一音频设备模型（V2.2）。</summary>
public sealed record AudioDeviceDescriptor(
    string DeviceId,
    string DeviceName,
    string DeviceType,
    string Direction,
    string State,
    bool IsDefault,
    bool IsAvailable,
    IReadOnlyList<AudioFormatInfo> SupportedFormats,
    long LastSeenAt);

/// <summary>进程快照（只读、可序列化）。</summary>
public sealed record ProcessSnapshotItem(
    int ProcessId,
    int ParentProcessId,
    string ProcessName,
    string? ExecutableName,
    string? AppPath,
    string? DisplayName,
    string? ProductName,
    string? CompanyName,
    string? FileVersion,
    long? StartedAtMs,
    bool IsRunning);

/// <summary>从 Windows Audio Session API 读到的一条原始音频会话。</summary>
public sealed record RawAudioSession(
    string SessionId,
    string SessionInstanceId,
    int ProcessId,
    string State,
    float Volume,
    bool Muted,
    float PeakLevel,
    bool IsSystemSounds,
    string DeviceId,
    string DeviceName,
    string? DisplayName);

/// <summary>应用级音频来源。</summary>
public sealed record AudioApplicationInfo(
    string SourceId,
    int ProcessId,
    int RootProcessId,
    int CaptureProcessId,
    string ProcessName,
    string? AppPath,
    string DisplayName,
    string? ProductName,
    long? StartedAtMs,
    bool IsRunning,
    bool HasAudioSession,
    string SessionState,
    float PeakLevel,
    float Volume,
    bool Muted,
    bool IsTencentMeeting,
    bool IsBrowser,
    string Attribution,
    IReadOnlyList<int> RelatedProcessIds);

/// <summary>音频会话与进程映射结果。</summary>
public sealed record AudioSessionInfo(
    string SessionId,
    string SessionInstanceId,
    int ProcessId,
    int RootProcessId,
    string ProcessName,
    string? AppPath,
    string? DisplayName,
    string State,
    float Volume,
    bool Muted,
    float PeakLevel,
    bool IsSystemSounds,
    string DeviceId,
    string DeviceName,
    bool IsTencentMeeting,
    bool IsBrowser,
    string Attribution);

/// <summary>进程级 loopback 兼容性判断。</summary>
public sealed record ProcessLoopbackSupport(
    bool Supported,
    int MinimumBuild,
    int WindowsBuild,
    bool ApiPresent,
    string Mode,
    string? Reason);

/// <summary>腾讯会议音频源状态（发现阶段；CAPTURING/DATA_RECEIVED/FAILED 由 Core 结合采集状态叠加）。</summary>
public sealed record TencentMeetingAudioReport(
    string State,
    string? FailureReason,
    string? FailureCode,
    bool AppFound,
    bool SessionFound,
    bool AudioActive,
    bool CaptureAvailable,
    bool Capturing,
    bool DataReceived,
    bool ProcessLoopbackSupported,
    int? RootProcessId,
    int? CaptureProcessId,
    IReadOnlyList<ProcessSnapshotItem> Processes,
    IReadOnlyList<AudioSessionInfo> Sessions,
    string? Note);

/// <summary>浏览器音频会话：只能标记为浏览器级，不得冒充腾讯会议独立音频。</summary>
public sealed record BrowserAudioReport(
    bool Detected,
    IReadOnlyList<AudioSessionInfo> Sessions,
    string Note);

/// <summary>一次完整扫描结果，是 <c>--scan-audio</c> 与 Core 发现接口的事实源。</summary>
public sealed record AudioDiscoverySnapshot(
    bool Supported,
    string Platform,
    int WindowsBuild,
    long ScannedAt,
    int DurationMs,
    ProcessLoopbackSupport ProcessLoopback,
    IReadOnlyList<AudioDeviceDescriptor> Devices,
    IReadOnlyList<AudioApplicationInfo> Applications,
    IReadOnlyList<AudioSessionInfo> AudioSessions,
    TencentMeetingAudioReport TencentMeeting,
    BrowserAudioReport Browser,
    IReadOnlyList<string> Warnings);
