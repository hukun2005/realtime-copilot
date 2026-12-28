using System.Diagnostics;
using System.Runtime.Versioning;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading.Channels;
using Microsoft.Extensions.Logging;
using NAudio.CoreAudioApi;
using RealtimeCopilot.AudioCapture.Audio;
using RealtimeCopilot.AudioCapture.Capture;

namespace RealtimeCopilot.AudioCapture.Control;

/// <summary>采集来源元数据（可与 Windows COM 对象无关地跨 IPC 传输）。</summary>
public sealed record CaptureSourceMetadataReport(
    [property: JsonPropertyName("sourceId")] string SourceId,
    [property: JsonPropertyName("sourceType")] string SourceType,
    [property: JsonPropertyName("captureMode")] string CaptureMode,
    [property: JsonPropertyName("processId")] int? ProcessId,
    [property: JsonPropertyName("processName")] string? ProcessName,
    [property: JsonPropertyName("deviceId")] string? DeviceId,
    [property: JsonPropertyName("deviceName")] string? DeviceName,
    [property: JsonPropertyName("timestamp")] long Timestamp,
    [property: JsonPropertyName("status")] string Status);

/// <summary>进程级采集失败并自动回退到系统回环的记录。</summary>
public sealed record CaptureFallbackReport(
    [property: JsonPropertyName("used")] bool Used,
    [property: JsonPropertyName("fromMode")] string FromMode,
    [property: JsonPropertyName("toMode")] string ToMode,
    [property: JsonPropertyName("reason")] string Reason,
    [property: JsonPropertyName("code")] string Code);

/// <summary>一条 <c>audio.status</c> 上报。</summary>
/// <param name="State">idle/starting/capturing/stopping/error。</param>
/// <param name="Source">loopback/mic/null。</param>
/// <param name="DeviceId">设备端点 ID。</param>
/// <param name="Mode">loopback/mic/process。</param>
/// <param name="Since">进入该状态的时间戳（毫秒）。</param>
/// <param name="Error">人类可读错误说明。</param>
/// <param name="ErrorCode">稳定错误码。</param>
/// <param name="CaptureSource">V2.2 来源元数据（可选，向后兼容）。</param>
/// <param name="Fallback">V2.2 回退记录（可选，向后兼容）。</param>
public sealed record AudioStatusReport(
    [property: JsonPropertyName("state")] string State,
    [property: JsonPropertyName("source")] string? Source,
    [property: JsonPropertyName("deviceId")] string? DeviceId,
    [property: JsonPropertyName("mode")] string? Mode,
    [property: JsonPropertyName("since")] long Since,
    [property: JsonPropertyName("error")] string? Error = null,
    [property: JsonPropertyName("errorCode")] string? ErrorCode = null,
    [property: JsonPropertyName("captureSource")] CaptureSourceMetadataReport? CaptureSource = null,
    [property: JsonPropertyName("fallback")] CaptureFallbackReport? Fallback = null);

/// <summary>
/// 控制模式下的采集执行器：响应 capture.start / capture.stop，并上报 audio.status。
/// </summary>
/// <remarks>
/// 由 Core 拉起时使用（<c>RTC_CAPTURE_CONTROL=1</c>）。没有收到 start 就不会采集。
/// V2.2 支持系统回环与进程级 loopback；进程级失败时按 allowFallback 自动回退到系统回环。
/// 所有开始/停止/恢复/回退/设备变化处理都在同一把异步锁下串行执行，并用 generation 隔离过期会话，
/// 避免旧会话的失败回调污染新会话或产生重复采集。
/// </remarks>
[SupportedOSPlatform("windows")]
public sealed class CaptureControl : IAsyncDisposable
{
    private readonly CoreClient _client;
    private readonly ILoggerFactory _loggers;
    private readonly ILogger _logger;
    private readonly SemaphoreSlim _gate = new(1, 1);
    private readonly List<Session> _sessions = [];
    private ActiveCapture? _active;
    private int _generation;
    private bool _disposed;

    private sealed record StartRequest(
        string? DeviceId,
        int? ProcessId,
        string RequestedMode,
        bool IncludeProcessTree,
        bool AllowFallback,
        bool MicEnabled,
        bool Simulated);

    private sealed record Session(
        IAudioFrameSource Source,
        FrameStreamer Streamer,
        CancellationTokenSource Cancellation,
        Task Task,
        string Role,
        string Mode,
        int Generation);

    private sealed class ActiveCapture
    {
        public required StartRequest Request { get; init; }
        public required int Generation { get; init; }
        public required string Mode { get; init; }
        public string? ResolvedDeviceId { get; init; }
        public string? DeviceName { get; init; }
        public int? ProcessId { get; init; }
        public string? ProcessName { get; init; }
        public CaptureFallbackReport? Fallback { get; init; }
        public string? BaselineDefaultId { get; init; }
        public AudioDeviceWatcher? Watcher { get; set; }
        public CancellationTokenSource? WatchCancellation { get; set; }
    }

    /// <summary>创建执行器。</summary>
    /// <param name="client">已连接的 Core 客户端。</param>
    /// <param name="loggers">日志工厂。</param>
    /// <param name="logger">控制面日志。</param>
    public CaptureControl(CoreClient client, ILoggerFactory loggers, ILogger logger)
    {
        _client = client;
        _loggers = loggers;
        _logger = logger;
    }

    /// <summary>当前是否在采集。</summary>
    public bool Capturing => _sessions.Count > 0;

    /// <summary>处理控制命令。</summary>
    /// <param name="type">capture.start 或 capture.stop。</param>
    /// <param name="payload">命令负载。</param>
    /// <returns>处理完成的任务。</returns>
    public async Task HandleAsync(string type, JsonElement payload)
    {
        if (type == "capture.start")
        {
            await StartAsync(payload).ConfigureAwait(false);
        }
        else
        {
            await StopAsync(CancellationToken.None).ConfigureAwait(false);
        }
    }

    private async Task StartAsync(JsonElement payload)
    {
        await _gate.WaitAsync().ConfigureAwait(false);
        try
        {
            if (_sessions.Count > 0)
            {
                // 幂等：已经在采集就不再拉起第二份；重发当前真实来源状态。
                _logger.LogInformation("capture.start ignored: already capturing");
                if (_active is not null)
                {
                    await PublishCapturingAsync(_active, CancellationToken.None).ConfigureAwait(false);
                }

                return;
            }

            var request = ParseRequest(payload);
            var generation = ++_generation;
            var processName = request.ProcessId is > 0 ? TryGetProcessName(request.ProcessId.Value) : null;
            var requestedMode = request.RequestedMode;
            var startMetadata = BuildMetadata(requestedMode, request.ProcessId, processName, request.DeviceId, null, "starting");

            await PublishAsync(
                "starting",
                "loopback",
                request.DeviceId,
                requestedMode,
                null,
                null,
                startMetadata,
                null,
                CancellationToken.None).ConfigureAwait(false);

            if (requestedMode == "process")
            {
                try
                {
                    var active = await StartProcessLockedAsync(request, processName, generation, CancellationToken.None).ConfigureAwait(false);
                    _active = active;
                    await PublishCapturingAsync(active, CancellationToken.None).ConfigureAwait(false);
                    _logger.LogInformation("capture started: mode=process pid={Pid} sources={Count}", active.ProcessId, _sessions.Count);
                }
                catch (Exception exception) when (exception is not OperationCanceledException)
                {
                    var failureCode = exception is CaptureFailedException failed ? failed.Code : "process_loopback_init_failed";
                    _logger.LogWarning(exception, "process capture start failed: code={Code} pid={Pid}", failureCode, request.ProcessId);
                    await StopSessionsLockedAsync().ConfigureAwait(false);
                    _active = null;

                    if (!request.AllowFallback || failureCode == "mic_unavailable")
                    {
                        var failedMetadata = BuildMetadata("process", request.ProcessId, processName, null, null, "error");
                        await PublishAsync(
                            "error",
                            "loopback",
                            null,
                            "process",
                            Truncate(exception.Message, 500),
                            failureCode,
                            failedMetadata,
                            null,
                            CancellationToken.None).ConfigureAwait(false);
                        return;
                    }

                    var fallback = new CaptureFallbackReport(
                        true,
                        "process",
                        "loopback",
                        Truncate(exception.Message, 500),
                        failureCode);
                    await TryStartFallbackLockedAsync(request, generation, fallback, CancellationToken.None).ConfigureAwait(false);
                }

                return;
            }

            try
            {
                var active = await StartLoopbackLockedAsync(request, generation, null, CancellationToken.None).ConfigureAwait(false);
                _active = active;
                await PublishCapturingAsync(active, CancellationToken.None).ConfigureAwait(false);
                _logger.LogInformation(
                    "capture started: mode=loopback device={Device} sources={Count}",
                    active.ResolvedDeviceId ?? "<default>",
                    _sessions.Count);
            }
            catch (Exception exception) when (exception is not OperationCanceledException)
            {
                _logger.LogError(exception, "capture start failed");
                await StopSessionsLockedAsync().ConfigureAwait(false);
                _active = null;
                var code = exception is CaptureFailedException failed ? failed.Code : "capture_failed";
                var metadata = BuildMetadata("loopback", null, null, request.DeviceId, null, "error");
                await PublishAsync(
                    "error",
                    "loopback",
                    request.DeviceId,
                    "loopback",
                    Truncate(exception.Message, 500),
                    code,
                    metadata,
                    null,
                    CancellationToken.None).ConfigureAwait(false);
            }
        }
        finally
        {
            _gate.Release();
        }
    }

    /// <summary>停止采集并上报 idle。</summary>
    /// <param name="cancellationToken">取消令牌。</param>
    /// <returns>停止完成的任务。</returns>
    public async Task StopAsync(CancellationToken cancellationToken)
    {
        await _gate.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            var active = _active;
            if (active is not null)
            {
                CancelWatch(active);
            }

            _active = null;
            _generation++;

            if (_sessions.Count == 0)
            {
                await PublishAsync("idle", null, null, null, null, null, null, null, cancellationToken).ConfigureAwait(false);
                return;
            }

            var metadata = active is null
                ? null
                : BuildMetadata(active.Mode, active.ProcessId, active.ProcessName, active.ResolvedDeviceId, active.DeviceName, "stopping");
            await PublishAsync(
                "stopping",
                "loopback",
                active?.ResolvedDeviceId,
                active?.Mode,
                null,
                null,
                metadata,
                active?.Fallback,
                cancellationToken).ConfigureAwait(false);
            await StopSessionsLockedAsync().ConfigureAwait(false);
            _logger.LogInformation("capture stopped");
            await PublishAsync("idle", null, null, null, null, null, null, null, cancellationToken).ConfigureAwait(false);
        }
        finally
        {
            _gate.Release();
        }
    }

    /// <inheritdoc />
    public async ValueTask DisposeAsync()
    {
        if (_disposed)
        {
            return;
        }

        _disposed = true;
        await _gate.WaitAsync().ConfigureAwait(false);
        try
        {
            if (_active is not null)
            {
                CancelWatch(_active);
                _active = null;
            }

            _generation++;
            await StopSessionsLockedAsync().ConfigureAwait(false);
        }
        finally
        {
            _gate.Release();
            _gate.Dispose();
        }

        GC.SuppressFinalize(this);
    }

    private async Task<ActiveCapture> StartProcessLockedAsync(
        StartRequest request,
        string? processName,
        int generation,
        CancellationToken cancellationToken)
    {
        if (request.ProcessId is not > 0)
        {
            throw new CaptureFailedException("process_not_found", "process loopback requires a valid target process id");
        }

        IAudioFrameSource source = request.Simulated
            ? new SimulatedFrameSource()
            : new ProcessLoopbackCaptureSource(
                request.ProcessId.Value,
                request.IncludeProcessTree
                    ? ProcessLoopbackMode.IncludeTargetProcessTree
                    : ProcessLoopbackMode.ExcludeTargetProcessTree,
                _loggers.CreateLogger<ProcessLoopbackCaptureSource>());
        var session = StartSession(source, "main", "process", generation, cancellationToken);
        await WaitStartedAsync(session, TimeSpan.FromSeconds(8), cancellationToken).ConfigureAwait(false);

        if (request.MicEnabled)
        {
            await StartMicLockedAsync(request, generation, cancellationToken).ConfigureAwait(false);
        }

        return new ActiveCapture
        {
            Request = request,
            Generation = generation,
            Mode = "process",
            ProcessId = request.ProcessId,
            ProcessName = processName ?? (request.Simulated ? "Simulated Process" : TryGetProcessName(request.ProcessId.Value)),
        };
    }

    private async Task<ActiveCapture> StartLoopbackLockedAsync(
        StartRequest request,
        int generation,
        CaptureFallbackReport? fallback,
        CancellationToken cancellationToken)
    {
        MMDevice? explicitDevice = null;
        string? resolvedDeviceId;
        string? deviceName;

        if (request.Simulated)
        {
            resolvedDeviceId = request.DeviceId;
            deviceName = "Simulated Loopback";
        }
        else
        {
            explicitDevice = DeviceCatalog.Resolve(request.DeviceId, DataFlow.Render);
            if (request.DeviceId is not null && explicitDevice is null)
            {
                throw new CaptureFailedException(
                    "device_not_found",
                    $"the selected audio output device is not available: {request.DeviceId}");
            }

            if (explicitDevice is not null)
            {
                resolvedDeviceId = explicitDevice.ID;
                deviceName = explicitDevice.FriendlyName;
            }
            else
            {
                var (defaultId, defaultName) = DeviceCatalog.DefaultLoopback();
                resolvedDeviceId = defaultId;
                deviceName = defaultName;
            }
        }

        IAudioFrameSource source = request.Simulated
            ? new SimulatedFrameSource()
            : new LoopbackCaptureSource(
                explicitDevice,
                _loggers.CreateLogger<LoopbackCaptureSource>());
        var session = StartSession(source, "main", "loopback", generation, cancellationToken);
        await WaitStartedAsync(session, TimeSpan.FromSeconds(5), cancellationToken).ConfigureAwait(false);

        if (request.MicEnabled)
        {
            await StartMicLockedAsync(request, generation, cancellationToken).ConfigureAwait(false);
        }

        var active = new ActiveCapture
        {
            Request = request,
            Generation = generation,
            Mode = "loopback",
            ResolvedDeviceId = resolvedDeviceId,
            DeviceName = deviceName,
            BaselineDefaultId = DeviceCatalog.DefaultId(DataFlow.Render),
            Fallback = fallback,
        };

        if (!request.Simulated)
        {
            StartWatch(active);
        }

        return active;
    }

    private async Task StartMicLockedAsync(StartRequest request, int generation, CancellationToken cancellationToken)
    {
        IAudioFrameSource micSource;
        if (request.Simulated)
        {
            micSource = new SimulatedFrameSource();
        }
        else
        {
            micSource = new MicrophoneCaptureSource(
                null,
                _loggers.CreateLogger<MicrophoneCaptureSource>());
        }

        var session = StartSession(micSource, "mic", "mic", generation, cancellationToken);
        try
        {
            await WaitStartedAsync(session, TimeSpan.FromSeconds(5), cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is not OperationCanceledException)
        {
            throw new CaptureFailedException("mic_unavailable", $"microphone capture failed: {exception.Message}");
        }
    }

    private async Task TryStartFallbackLockedAsync(
        StartRequest request,
        int generation,
        CaptureFallbackReport fallback,
        CancellationToken cancellationToken)
    {
        try
        {
            // 回退必须真正启动系统回环；失败则明确报错，不能伪装成功。
            var active = await StartLoopbackLockedAsync(request, generation, fallback, cancellationToken).ConfigureAwait(false);
            _active = active;
            await PublishCapturingAsync(active, cancellationToken).ConfigureAwait(false);
            _logger.LogWarning(
                "capture fell back to system loopback: from={From} code={Code} reason={Reason} device={Device}",
                fallback.FromMode,
                fallback.Code,
                fallback.Reason,
                active.ResolvedDeviceId ?? "<default>");
        }
        catch (Exception exception) when (exception is not OperationCanceledException)
        {
            await StopSessionsLockedAsync().ConfigureAwait(false);
            _active = null;
            _logger.LogError(exception, "fallback to system loopback failed");
            var message = $"process capture failed: {fallback.Reason}; fallback to system loopback failed: {exception.Message}";
            var metadata = BuildMetadata("loopback", null, null, request.DeviceId, null, "error");
            await PublishAsync(
                "error",
                "loopback",
                request.DeviceId,
                "loopback",
                Truncate(message, 500),
                "fallback_failed",
                metadata,
                fallback,
                cancellationToken).ConfigureAwait(false);
        }
    }

    private Session StartSession(IAudioFrameSource source, string role, string mode, int generation, CancellationToken cancellationToken)
    {
        var cancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        var streamer = new FrameStreamer(
            source,
            _client.SendBinaryAsync,
            _loggers.CreateLogger<FrameStreamer>());
        var task = streamer.RunAsync(cancellation.Token);
        var session = new Session(source, streamer, cancellation, task, role, mode, generation);
        _sessions.Add(session);
        _ = MonitorAsync(session);
        return session;
    }

    private static async Task WaitStartedAsync(Session session, TimeSpan timeout, CancellationToken cancellationToken)
    {
        try
        {
            await session.Streamer.Started.WaitAsync(timeout, cancellationToken).ConfigureAwait(false);
        }
        catch (TimeoutException)
        {
            throw new CaptureFailedException("capture_start_timeout", $"capture source did not start within {timeout.TotalSeconds:F0}s");
        }
    }

    private async Task MonitorAsync(Session session)
    {
        CaptureFailedException failure;
        try
        {
            await session.Task.ConfigureAwait(false);
            return;
        }
        catch (OperationCanceledException)
        {
            return;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            failure = exception as CaptureFailedException ?? new CaptureFailedException("capture_failed", exception.Message);
        }

        await _gate.WaitAsync().ConfigureAwait(false);
        try
        {
            if (_disposed || session.Generation != _generation || !_sessions.Contains(session))
            {
                // 过期会话（已被停止/替换/回退）的失败回调必须忽略。
                return;
            }

            _logger.LogError(failure, "capture failed: source={Source} code={Code} message={Message}", session.Source.Source, failure.Code, failure.Message);
            var active = _active;
            if (active is null)
            {
                await StopSessionsLockedAsync().ConfigureAwait(false);
                return;
            }

            if (session.Role == "mic")
            {
                CancelWatch(active);
                await StopSessionsLockedAsync().ConfigureAwait(false);
                _active = null;
                var metadata = BuildMetadata(active.Mode, active.ProcessId, active.ProcessName, active.ResolvedDeviceId, active.DeviceName, "error");
                await PublishAsync(
                    "error",
                    "loopback",
                    active.ResolvedDeviceId,
                    active.Mode,
                    Truncate(failure.Message, 500),
                    failure.Code,
                    metadata,
                    active.Fallback,
                    CancellationToken.None).ConfigureAwait(false);
                return;
            }

            if (active.Mode == "process")
            {
                await StopSessionsLockedAsync().ConfigureAwait(false);
                _active = null;
                if (active.Fallback?.Used != true && active.Request.AllowFallback)
                {
                    var fallback = new CaptureFallbackReport(true, "process", "loopback", Truncate(failure.Message, 500), failure.Code);
                    await TryStartFallbackLockedAsync(active.Request, active.Generation, fallback, CancellationToken.None).ConfigureAwait(false);
                    return;
                }

                var metadata = BuildMetadata("process", active.ProcessId, active.ProcessName, null, null, "error");
                await PublishAsync(
                    "error",
                    "loopback",
                    null,
                    "process",
                    Truncate(failure.Message, 500),
                    failure.Code,
                    metadata,
                    active.Fallback,
                    CancellationToken.None).ConfigureAwait(false);
                return;
            }

            if (failure.Code == "device_lost" && active.Request.DeviceId is null)
            {
                await RecoverDefaultLockedAsync(active, CancellationToken.None).ConfigureAwait(false);
                return;
            }

            CancelWatch(active);
            await StopSessionsLockedAsync().ConfigureAwait(false);
            _active = null;
            var isDeviceLost = failure.Code == "device_lost";
            var message = isDeviceLost && active.Request.DeviceId is not null
                ? "the selected audio device is no longer available"
                : failure.Message;
            var errorMetadata = BuildMetadata("loopback", null, null, active.ResolvedDeviceId, active.DeviceName, "error");
            await PublishAsync(
                "error",
                "loopback",
                active.ResolvedDeviceId,
                "loopback",
                Truncate(message, 500),
                isDeviceLost && active.Request.DeviceId is not null ? "device_lost" : failure.Code,
                errorMetadata,
                active.Fallback,
                CancellationToken.None).ConfigureAwait(false);
        }
        finally
        {
            _gate.Release();
        }
    }

    private async Task RecoverDefaultLockedAsync(ActiveCapture active, CancellationToken cancellationToken)
    {
        CancelWatch(active);
        await StopSessionsLockedAsync().ConfigureAwait(false);
        _active = null;
        var generation = ++_generation;
        _logger.LogWarning("recovering default audio device");

        var request = active.Request with { DeviceId = null };
        for (var attempt = 1; attempt <= RecoveryPolicy.MaxAttempts; attempt++)
        {
            try
            {
                var starting = BuildMetadata("loopback", null, null, null, null, "recovering");
                await PublishAsync(
                    "starting",
                    "loopback",
                    DeviceCatalog.DefaultId(DataFlow.Render),
                    "loopback",
                    $"recovering audio device (attempt {attempt}/{RecoveryPolicy.MaxAttempts})",
                    "recovering",
                    starting,
                    active.Fallback,
                    cancellationToken).ConfigureAwait(false);

                var recovered = await StartLoopbackLockedAsync(request, generation, active.Fallback, cancellationToken).ConfigureAwait(false);
                _active = recovered;
                await PublishCapturingAsync(recovered, cancellationToken).ConfigureAwait(false);
                _logger.LogInformation("audio device recovered: device={Device} attempt={Attempt}", recovered.ResolvedDeviceId ?? "<default>", attempt);
                return;
            }
            catch (Exception exception) when (exception is not OperationCanceledException)
            {
                _logger.LogWarning(exception, "device recovery attempt {Attempt} failed", attempt);
                await StopSessionsLockedAsync().ConfigureAwait(false);
                _active = null;
                if (attempt < RecoveryPolicy.MaxAttempts)
                {
                    await Task.Delay(RecoveryPolicy.DelayFor(attempt), cancellationToken).ConfigureAwait(false);
                }
            }
        }

        var metadata = BuildMetadata("loopback", null, null, null, null, "error");
        await PublishAsync(
            "error",
            "loopback",
            null,
            "loopback",
            "audio device recovery failed after 3 attempts",
            "device_unavailable",
            metadata,
            active.Fallback,
            cancellationToken).ConfigureAwait(false);
    }

    private void StartWatch(ActiveCapture active)
    {
        CancelWatch(active);
        var channel = Channel.CreateBounded<AudioDeviceChange>(new BoundedChannelOptions(8)
        {
            FullMode = BoundedChannelFullMode.DropOldest,
            SingleReader = true,
        });
        try
        {
            var watcher = new AudioDeviceWatcher();
            watcher.Changed += change => channel.Writer.TryWrite(change);
            active.Watcher = watcher;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // 通知客户端不可用时仍保留低频安全检查，但记录原因。
            _logger.LogWarning(exception, "device change watcher unavailable; using periodic fallback check");
        }

        var cancellation = new CancellationTokenSource();
        active.WatchCancellation = cancellation;
        var token = cancellation.Token;

        _ = Task.Run(async () =>
        {
            try
            {
                await foreach (var change in channel.Reader.ReadAllAsync(token).ConfigureAwait(false))
                {
                    await HandleDeviceCheckAsync(active, change, token).ConfigureAwait(false);
                }
            }
            catch (OperationCanceledException)
            {
                // 正常停止。
            }
        }, CancellationToken.None);

        _ = Task.Run(async () =>
        {
            try
            {
                while (!token.IsCancellationRequested)
                {
                    await Task.Delay(TimeSpan.FromSeconds(15), token).ConfigureAwait(false);
                    await HandleDeviceCheckAsync(active, null, token).ConfigureAwait(false);
                }
            }
            catch (OperationCanceledException)
            {
                // 正常停止。
            }
        }, CancellationToken.None);
    }

    private void CancelWatch(ActiveCapture active)
    {
        active.WatchCancellation?.Cancel();
        active.WatchCancellation?.Dispose();
        active.WatchCancellation = null;
        active.Watcher?.Dispose();
        active.Watcher = null;
    }

    private async Task HandleDeviceCheckAsync(ActiveCapture active, AudioDeviceChange? change, CancellationToken cancellationToken)
    {
        await _gate.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            if (_disposed
                || !ReferenceEquals(_active, active)
                || active.Generation != _generation
                || active.Mode != "loopback"
                || cancellationToken.IsCancellationRequested)
            {
                return;
            }

            if (active.Request.Simulated)
            {
                return;
            }

            if (active.Request.DeviceId is not null)
            {
                var stillAvailable = DeviceCatalog.DiscoverDevices()
                    .Any(device => device.Direction == "playback"
                        && device.IsAvailable
                        && string.Equals(device.DeviceId, active.Request.DeviceId, StringComparison.Ordinal));
                if (!stillAvailable)
                {
                    _logger.LogError("explicit audio device disappeared: {Device}", active.Request.DeviceId);
                    CancelWatch(active);
                    await StopSessionsLockedAsync().ConfigureAwait(false);
                    _active = null;
                    var metadata = BuildMetadata("loopback", null, null, active.ResolvedDeviceId, active.DeviceName, "error");
                    await PublishAsync(
                        "error",
                        "loopback",
                        active.ResolvedDeviceId,
                        "loopback",
                        "the selected audio device is no longer available",
                        "device_lost",
                        metadata,
                        active.Fallback,
                        CancellationToken.None).ConfigureAwait(false);
                }

                return;
            }

            var current = DeviceCatalog.DefaultId(DataFlow.Render);
            if (current is not null
                && !string.Equals(current, active.BaselineDefaultId, StringComparison.Ordinal))
            {
                _logger.LogWarning("default audio device changed during capture: {Old} -> {New}", active.BaselineDefaultId, current);
                await RecoverDefaultLockedAsync(active, cancellationToken).ConfigureAwait(false);
                return;
            }

            if (change is not null && change.Kind == "default_device_changed" && current is null)
            {
                _logger.LogWarning("default audio device became unavailable during capture");
                await RecoverDefaultLockedAsync(active, cancellationToken).ConfigureAwait(false);
            }
        }
        catch (OperationCanceledException)
        {
            // 正常停止。
        }
        finally
        {
            _gate.Release();
        }
    }

    private async Task StopSessionsLockedAsync()
    {
        var sessions = _sessions.ToList();
        _sessions.Clear();
        foreach (var session in sessions)
        {
            session.Cancellation.Cancel();
        }

        foreach (var session in sessions)
        {
            try
            {
                await session.Task.WaitAsync(TimeSpan.FromSeconds(3)).ConfigureAwait(false);
            }
            catch (Exception)
            {
                // 已经记录过失败原因或正在取消；停止流程继续。
            }

            try
            {
                await session.Streamer.DisposeAsync().ConfigureAwait(false);
            }
            catch (Exception)
            {
                // 清理失败不阻塞其他会话释放。
            }

            session.Cancellation.Dispose();
        }
    }

    private Task PublishCapturingAsync(ActiveCapture active, CancellationToken cancellationToken)
    {
        var metadata = BuildMetadata(
            active.Mode,
            active.ProcessId,
            active.ProcessName,
            active.ResolvedDeviceId,
            active.DeviceName,
            "capturing");
        return PublishAsync(
            "capturing",
            "loopback",
            active.ResolvedDeviceId,
            active.Mode,
            null,
            null,
            metadata,
            active.Fallback,
            cancellationToken);
    }

    private async Task PublishAsync(
        string state,
        string? source,
        string? deviceId,
        string? mode,
        string? error,
        string? errorCode,
        CaptureSourceMetadataReport? captureSource,
        CaptureFallbackReport? fallback,
        CancellationToken cancellationToken = default)
    {
        var report = new AudioStatusReport(
            state,
            source,
            deviceId,
            mode,
            DateTimeOffset.UtcNow.ToUnixTimeMilliseconds(),
            error,
            errorCode,
            captureSource,
            fallback);
        try
        {
            await _client.SendStatusAsync(report, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is CoreConnectionException or OperationCanceledException)
        {
            _logger.LogDebug("status report dropped: {Message}", exception.Message);
        }
    }

    private static CaptureSourceMetadataReport BuildMetadata(
        string mode,
        int? processId,
        string? processName,
        string? deviceId,
        string? deviceName,
        string status)
    {
        var timestamp = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        if (string.Equals(mode, "process", StringComparison.Ordinal))
        {
            return new CaptureSourceMetadataReport(
                processId is > 0 ? $"process:{processId}" : "process:unknown",
                "process_loopback",
                "process_loopback",
                processId is > 0 ? processId : null,
                processName,
                null,
                null,
                timestamp,
                status);
        }

        return new CaptureSourceMetadataReport(
            $"device:{deviceId ?? "default"}",
            "system_loopback",
            "system_loopback",
            null,
            null,
            deviceId,
            deviceName,
            timestamp,
            status);
    }

    private static StartRequest ParseRequest(JsonElement payload)
    {
        var deviceId = ReadOptionalString(payload, "loopback", "deviceId");
        var processId = ReadOptionalInt(payload, "loopback", "processId");
        var mode = ReadOptionalString(payload, "loopback", "mode");
        var includeTree = ReadOptionalBool(payload, "loopback", "includeProcessTree") ?? true;
        var allowFallback = ReadOptionalBool(payload, null, "allowFallback") ?? true;
        var micEnabled = payload.TryGetProperty("mic", out var mic)
            && mic.ValueKind == JsonValueKind.Object
            && mic.TryGetProperty("enabled", out var enabled)
            && enabled.ValueKind == JsonValueKind.True;
        var simulated = string.Equals(Environment.GetEnvironmentVariable("RTC_CAPTURE_SIMULATED"), "1", StringComparison.Ordinal);
        var requestedMode = string.Equals(mode, "process", StringComparison.OrdinalIgnoreCase)
            || (processId is not null && !string.Equals(mode, "loopback", StringComparison.OrdinalIgnoreCase))
            ? "process"
            : "loopback";
        return new StartRequest(deviceId, processId, requestedMode, includeTree, allowFallback, micEnabled, simulated);
    }

    private static string? ReadOptionalString(JsonElement payload, string? section, string property)
    {
        var element = GetSection(payload, section);
        return element is { } value
            && value.TryGetProperty(property, out var propertyValue)
            && propertyValue.ValueKind == JsonValueKind.String
                ? propertyValue.GetString()
                : null;
    }

    private static int? ReadOptionalInt(JsonElement payload, string section, string property)
    {
        var element = GetSection(payload, section);
        return element is { } value
            && value.TryGetProperty(property, out var propertyValue)
            && propertyValue.ValueKind == JsonValueKind.Number
            && propertyValue.TryGetInt32(out var parsed)
                ? parsed
                : null;
    }

    private static bool? ReadOptionalBool(JsonElement payload, string? section, string property)
    {
        var element = GetSection(payload, section);
        if (element is not { } value || !value.TryGetProperty(property, out var propertyValue))
        {
            return null;
        }

        return propertyValue.ValueKind switch
        {
            JsonValueKind.True => true,
            JsonValueKind.False => false,
            _ => null,
        };
    }

    private static JsonElement? GetSection(JsonElement payload, string? section)
    {
        if (payload.ValueKind != JsonValueKind.Object)
        {
            return null;
        }

        if (section is null)
        {
            return payload;
        }

        return payload.TryGetProperty(section, out var element) && element.ValueKind == JsonValueKind.Object
            ? element
            : null;
    }

    private static string? TryGetProcessName(int processId)
    {
        try
        {
            using var process = Process.GetProcessById(processId);
            return process.ProcessName;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return null;
        }
    }

    private static string Truncate(string value, int maxLength) =>
        value.Length <= maxLength ? value : value[..maxLength];
}
