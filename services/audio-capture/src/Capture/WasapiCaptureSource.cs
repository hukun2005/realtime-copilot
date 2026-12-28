using System.Diagnostics;
using System.Runtime.Versioning;
using NAudio.CoreAudioApi;
using NAudio.Wave;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using NAudio.Wave.SampleProviders;
using RealtimeCopilot.AudioCapture.Audio;

namespace RealtimeCopilot.AudioCapture.Capture;

/// <summary>
/// WASAPI 采集基类：设备回调 → 缓冲 → 重采样到 16kHz 单声道 → 20ms 分帧 → 事件。
/// </summary>
/// <remarks>
/// 使用 NAudio 3.x 的 <see cref="WasapiRecorderBuilder"/>（<c>WasapiCapture</c> 已标记过时）。
/// 只在 Windows 上实例化；Linux CI 只编译并运行纯逻辑测试。
/// 设备线程只做入缓冲，重采样与分帧在独立泵任务上执行，避免阻塞音频回调。
/// </remarks>
[SupportedOSPlatform("windows")]
public abstract class WasapiCaptureSourceBase : IAudioFrameSource
{
    private readonly MMDevice? _device;
    private readonly ILogger _logger;
    private WasapiRecorder? _recorder;
    private BufferedWaveProvider? _buffer;
    private CancellationTokenSource? _cancellation;
    private Task? _pump;
    private AudioFramer? _framer;
    private CaptureDataAvailableHandler? _dataHandler;
    private EventHandler<StoppedEventArgs>? _stoppedHandler;
    private long _bufferOverflows;
    private long _callbacks;
    private volatile bool _stopping;

    /// <summary>创建采集源。</summary>
    /// <param name="device">目标端点；<c>null</c> 表示系统默认设备。</param>
    /// <param name="logger">诊断日志。</param>
    protected WasapiCaptureSourceBase(MMDevice? device, ILogger? logger = null)
    {
        _device = device;
        _logger = logger ?? NullLogger.Instance;
    }

    /// <inheritdoc />
    public abstract string Source { get; }

    /// <inheritdoc />
    public event EventHandler<AudioFrame>? FrameAvailable;

    /// <inheritdoc />
    public event EventHandler<CaptureFailure>? Failed;

    /// <summary>缓冲区溢出次数（设备回调快于泵任务时发生）。</summary>
    public long BufferOverflows => Interlocked.Read(ref _bufferOverflows);

    /// <summary>设备回调次数。</summary>
    public long Callbacks => Interlocked.Read(ref _callbacks);

    /// <summary>是否按 loopback 方式打开（否则按采集设备打开）。</summary>
    protected abstract bool IsLoopback { get; }

    /// <summary>协议来源码。</summary>
    protected abstract byte SourceCode { get; }

    /// <inheritdoc />
    public virtual async Task StartAsync(CancellationToken cancellationToken)
    {
        if (_recorder is not null)
        {
            return;
        }

        var builder = CreateRecorderBuilder();
        // 进程级 loopback 激活是异步的（ActivateAudioInterfaceAsync），必须走 BuildAsync；
        // 对普通 loopback/mic，NAudio 的 BuildAsync 等价于同步 Build。
        var recorder = await builder.BuildAsync().WaitAsync(cancellationToken).ConfigureAwait(false);
        _recorder = recorder;
        // 设备通常给出 WAVE_FORMAT_EXTENSIBLE；转成标准格式后 ToSampleProvider 才能正确识别 float/PCM。
        var captureFormat = recorder.WaveFormat.AsStandardWaveFormat();
        _buffer = new BufferedWaveProvider(captureFormat, TimeSpan.FromSeconds(2))
        {
            DiscardOnBufferOverflow = true,
            // 数据不足时只返回已有样本，不能补零：补零会把真实音频静音化。
            ReadFully = false,
        };
        _framer = new AudioFramer(SourceCode, MonotonicClock.Nanoseconds());
        _cancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);

        _dataHandler = OnDataAvailable;
        _stoppedHandler = OnRecordingStopped;
        recorder.DataAvailable += _dataHandler;
        recorder.RecordingStopped += _stoppedHandler;
        recorder.StartRecording();

        _pump = Task.Run(() => PumpAsync(_cancellation.Token), CancellationToken.None);
    }

    /// <summary>子类可定制 NAudio builder（进程级 loopback 复用同一重采样/分帧链路）。</summary>
    protected virtual WasapiRecorderBuilder CreateRecorderBuilder()
    {
        // 只有显式指定端点时才 WithDevice：本机实测用 WithDevice(默认端点) 打开 loopback
        // 时，其他进程播放的音频会被采成静音；交给 builder 解析默认端点则正常。
        var builder = new WasapiRecorderBuilder()
            .WithSharedMode()
            .WithBufferLength(200);
        if (_device is not null)
        {
            builder.WithDevice(_device);
        }

        if (IsLoopback)
        {
            builder.WithLoopbackCapture();
        }

        return builder;
    }

    /// <summary>把 RecordingStopped 映射为稳定失败原因；进程级采集覆盖为 process_exited。</summary>
    protected virtual CaptureFailure MapStoppedFailure(StoppedEventArgs args)
    {
        var message = args.Exception?.Message ?? "the capture device stopped unexpectedly";
        return new CaptureFailure("device_lost", message);
    }

    /// <summary>子类在启动后检测到异常时上报失败（不会在主动停止期间触发）。</summary>
    protected void ReportFailure(CaptureFailure failure)
    {
        if (_stopping)
        {
            return;
        }

        Failed?.Invoke(this, failure);
    }

    /// <inheritdoc />
    public virtual async Task StopAsync(CancellationToken cancellationToken)
    {
        _stopping = true;
        _cancellation?.Cancel();

        var recorder = _recorder;
        if (recorder is not null)
        {
            try
            {
                recorder.StopRecording();
            }
            catch (Exception)
            {
                // 设备已消失时 StopRecording 可能抛异常；停止流程必须继续。
            }
        }

        if (_pump is not null)
        {
            try
            {
                await _pump.ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
                // 正常取消。
            }
        }

        if (recorder is not null)
        {
            if (_dataHandler is not null)
            {
                recorder.DataAvailable -= _dataHandler;
            }

            if (_stoppedHandler is not null)
            {
                recorder.RecordingStopped -= _stoppedHandler;
            }

            await recorder.DisposeAsync().ConfigureAwait(false);
        }

        _pump = null;
        _recorder = null;
        _buffer = null;
        _framer = null;
        _dataHandler = null;
        _stoppedHandler = null;
        _cancellation?.Dispose();
        _cancellation = null;
        _stopping = false;
        GC.KeepAlive(cancellationToken);
    }

    /// <inheritdoc />
    public async ValueTask DisposeAsync()
    {
        await StopAsync(CancellationToken.None).ConfigureAwait(false);
        GC.SuppressFinalize(this);
    }


    private void OnDataAvailable(
        ReadOnlySpan<byte> data,
        AudioClientBufferFlags flags,
        long devicePosition,
        long qpcPosition)
    {
        var buffer = _buffer;
        if (buffer is null || data.IsEmpty)
        {
            return;
        }

        if (Interlocked.Increment(ref _callbacks) == 1)
        {
            _logger.LogInformation(
                "first capture buffer: bytes={Bytes} format={Format} device={Device}",
                data.Length,
                buffer.WaveFormat,
                _device?.FriendlyName ?? "<default>");
        }

        buffer.AddSamples(data);
        if (buffer.BufferedBytes + data.Length > buffer.BufferLength)
        {
            Interlocked.Increment(ref _bufferOverflows);
        }
    }

    private void OnRecordingStopped(object? sender, StoppedEventArgs args)
    {
        if (_stopping)
        {
            return;
        }

        Failed?.Invoke(this, MapStoppedFailure(args));
    }

    private async Task PumpAsync(CancellationToken cancellationToken)
    {
        try
        {
            var pipeline = BuildPipeline();
            var samples = new float[AudioFrameCodec.PayloadBytes / 2];
            var bytes = new byte[AudioFrameCodec.PayloadBytes];
            var clock = Stopwatch.GetTimestamp();
            var frameTicks = (long)(AudioFrameCodec.FrameDurationMs / 1000.0 * Stopwatch.Frequency);

            while (!cancellationToken.IsCancellationRequested)
            {
                var framer = _framer;
                if (framer is null)
                {
                    return;
                }

                // 按"已产出的帧数 × 20ms"限速：缓冲区里可能堆了数秒数据，
                // 不限速就会瞬间把积压灌给 Core（触发 rate_limited）。
                var target = clock + ((long)framer.FramesEmitted * frameTicks);
                var now = Stopwatch.GetTimestamp();
                if (now < target)
                {
                    var delay = TimeSpan.FromSeconds((double)(target - now) / Stopwatch.Frequency);
                    await Task.Delay(delay, cancellationToken).ConfigureAwait(false);
                    continue;
                }

                // 落后超过 2 秒（例如系统挂起后恢复）就丢弃积压，避免长时间追赶。
                if (now - target > Stopwatch.Frequency * 2)
                {
                    _buffer?.ClearBuffer();
                }

                var read = pipeline.Read(samples);
                if (read <= 0)
                {
                    await Task.Delay(5, cancellationToken).ConfigureAwait(false);
                    continue;
                }


                var written = Pcm16.FromFloat(samples.AsSpan(0, read), bytes);
                foreach (var frame in framer.Append(bytes.AsSpan(0, written)))
                {
                    FrameAvailable?.Invoke(this, frame);
                }
            }
        }
        catch (OperationCanceledException)
        {
            // 正常停止。
        }
        catch (Exception exception)
        {
            Failed?.Invoke(this, new CaptureFailure("capture_failed", exception.Message));
        }
    }

    private ISampleProvider BuildPipeline()
    {
        var buffer = _buffer ?? throw new InvalidOperationException("capture is not started");
        ISampleProvider samples = buffer.ToSampleProvider();

        var channels = samples.WaveFormat.Channels;
        if (channels == 2)
        {
            samples = new StereoToMonoSampleProvider(samples) { LeftVolume = 0.5f, RightVolume = 0.5f };
        }
        else if (channels > 2)
        {
            throw new NotSupportedException($"multi-channel capture ({channels} channels) is not supported yet");
        }

        if (samples.WaveFormat.SampleRate != (int)AudioFrameCodec.SampleRate)
        {
            samples = new WdlResamplingSampleProvider(samples, (int)AudioFrameCodec.SampleRate);
        }

        return samples;
    }
}

/// <summary>系统输出（loopback）采集。</summary>
[SupportedOSPlatform("windows")]
public sealed class LoopbackCaptureSource : WasapiCaptureSourceBase
{
    /// <summary>创建 loopback 采集源。</summary>
    /// <param name="device">渲染端点；<c>null</c> 表示默认输出设备。</param>
    /// <param name="logger">诊断日志。</param>
    public LoopbackCaptureSource(MMDevice? device = null, ILogger? logger = null)
        : base(device, logger)
    {
    }

    /// <inheritdoc />
    public override string Source => "loopback";

    /// <inheritdoc />
    protected override bool IsLoopback => true;

    /// <inheritdoc />
    protected override byte SourceCode => AudioFrameCodec.SourceLoopback;
}

/// <summary>
/// Windows 进程级 loopback 采集（Windows 10 Build 20348+ / Windows 11）。
/// 通过 NAudio 3.3 的 WasapiRecorderBuilder.WithProcessLoopback 打开目标进程（可选含子进程树）音频，
/// 复用基类的重采样、PCM16 编码与 20ms 分帧链路；帧来源码保持 loopback，采集模式由 audio.status 元数据标识。
/// </summary>
[SupportedOSPlatform("windows")]
public sealed class ProcessLoopbackCaptureSource : WasapiCaptureSourceBase
{
    private readonly int _processId;
    private readonly ProcessLoopbackMode _mode;
    private readonly ILogger _logger;
    private CancellationTokenSource? _monitorCts;
    private Task? _monitor;
    private DateTime _startedAtUtc = DateTime.MinValue;

    /// <summary>创建进程级采集源。</summary>
    /// <param name="processId">目标进程 ID（进程树模式下覆盖其子进程）。</param>
    /// <param name="mode">包含或排除目标进程树。</param>
    /// <param name="logger">诊断日志。</param>
    public ProcessLoopbackCaptureSource(
        int processId,
        ProcessLoopbackMode mode = ProcessLoopbackMode.IncludeTargetProcessTree,
        ILogger? logger = null)
        : base(null, logger)
    {
        _processId = processId;
        _mode = mode;
        _logger = logger ?? NullLogger.Instance;
    }

    /// <inheritdoc />
    public override string Source => "process";

    /// <inheritdoc />
    protected override bool IsLoopback => true;

    /// <inheritdoc />
    protected override byte SourceCode => AudioFrameCodec.SourceLoopback;

    /// <inheritdoc />
    protected override WasapiRecorderBuilder CreateRecorderBuilder()
    {
        // CA1416：NAudio 将 WithProcessLoopback 标注为 Windows 10 19041+；
        // 实际是否可用仍以 ProcessLoopbackProbe.DetectSupport（Microsoft 文档：Build 20348+）为准。
        if (!OperatingSystem.IsWindowsVersionAtLeast(10, 0, 19041))
        {
            throw new CaptureFailedException("process_loopback_unsupported", "process loopback requires Windows 10 build 20348 or later");
        }

        return new WasapiRecorderBuilder()
            .WithSharedMode()
            .WithBufferLength(200)
            .WithProcessLoopback((uint)_processId, _mode);
    }

    /// <inheritdoc />
    public override async Task StartAsync(CancellationToken cancellationToken)
    {
        var support = ProcessLoopbackProbe.DetectSupport();
        if (!support.Supported)
        {
            throw new CaptureFailedException(
                "process_loopback_unsupported",
                support.Reason ?? "process loopback capture is not supported on this Windows build");
        }

        if (_processId <= 0 || !TryGetProcessStartUtc(_processId, out var startedAtUtc))
        {
            throw new CaptureFailedException("process_not_found", $"target process {_processId} is not running");
        }

        _startedAtUtc = startedAtUtc;
        try
        {
            await base.StartAsync(cancellationToken).ConfigureAwait(false);
        }
        catch (CaptureFailedException)
        {
            await StopAsync(CancellationToken.None).ConfigureAwait(false);
            throw;
        }
        catch (UnauthorizedAccessException exception)
        {
            await StopAsync(CancellationToken.None).ConfigureAwait(false);
            throw new CaptureFailedException("process_access_denied", $"access to process {_processId} was denied: {exception.Message}");
        }
        catch (System.Runtime.InteropServices.COMException exception) when (exception.HResult == unchecked((int)0x80070005))
        {
            await StopAsync(CancellationToken.None).ConfigureAwait(false);
            throw new CaptureFailedException("process_access_denied", $"access to process {_processId} was denied: {exception.Message}");
        }
        catch (Exception exception) when (exception is not OperationCanceledException)
        {
            await StopAsync(CancellationToken.None).ConfigureAwait(false);
            throw new CaptureFailedException(
                "process_loopback_init_failed",
                $"failed to initialize process loopback for pid {_processId}: {exception.Message}");
        }

        _monitorCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        _monitor = Task.Run(() => MonitorProcessAsync(_startedAtUtc, _monitorCts.Token), CancellationToken.None);
    }

    /// <inheritdoc />
    public override async Task StopAsync(CancellationToken cancellationToken)
    {
        var monitorCts = Interlocked.Exchange(ref _monitorCts, null);
        var monitor = Interlocked.Exchange(ref _monitor, null);
        monitorCts?.Cancel();
        if (monitor is not null)
        {
            try
            {
                await monitor.ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
                // 正常停止。
            }
        }

        monitorCts?.Dispose();
        await base.StopAsync(cancellationToken).ConfigureAwait(false);
    }

    /// <inheritdoc />
    protected override CaptureFailure MapStoppedFailure(StoppedEventArgs args)
    {
        if (!IsSameProcessAlive(_processId, _startedAtUtc))
        {
            return new CaptureFailure("process_exited", $"target process {_processId} exited");
        }

        var message = args.Exception?.Message ?? "process loopback capture stopped unexpectedly";
        return new CaptureFailure("process_loopback_stopped", message);
    }

    private async Task MonitorProcessAsync(DateTime startedAtUtc, CancellationToken cancellationToken)
    {
        try
        {
            while (!cancellationToken.IsCancellationRequested)
            {
                await Task.Delay(500, cancellationToken).ConfigureAwait(false);
                if (!IsSameProcessAlive(_processId, startedAtUtc))
                {
                    _logger.LogWarning("process loopback target exited: pid={Pid}", _processId);
                    ReportFailure(new CaptureFailure("process_exited", $"target process {_processId} exited"));
                    return;
                }
            }
        }
        catch (OperationCanceledException)
        {
            // 正常停止。
        }
    }

    private static bool TryGetProcessStartUtc(int processId, out DateTime startedAtUtc)
    {
        startedAtUtc = DateTime.MinValue;
        try
        {
            using var process = Process.GetProcessById(processId);
            if (process.HasExited)
            {
                return false;
            }

            try
            {
                startedAtUtc = process.StartTime.ToUniversalTime();
            }
            catch (Exception exception) when (exception is not OutOfMemoryException)
            {
                // 受保护/高权限进程可能读不到启动时间：只要进程存在仍允许尝试打开。
            }

            return true;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return false;
        }
    }

    private static bool IsSameProcessAlive(int processId, DateTime startedAtUtc)
    {
        try
        {
            using var process = Process.GetProcessById(processId);
            if (process.HasExited)
            {
                return false;
            }

            if (startedAtUtc == DateTime.MinValue)
            {
                return true;
            }

            try
            {
                // 防止 PID 复用后把新进程误认为原目标。
                return process.StartTime.ToUniversalTime() == startedAtUtc;
            }
            catch (Exception exception) when (exception is not OutOfMemoryException)
            {
                return true;
            }
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return false;
        }
    }
}

/// <summary>麦克风采集（默认关闭，需显式开启）。</summary>
[SupportedOSPlatform("windows")]
public sealed class MicrophoneCaptureSource : WasapiCaptureSourceBase
{
    /// <summary>创建麦克风采集源。</summary>
    /// <param name="device">采集端点；<c>null</c> 表示默认输入设备。</param>
    /// <param name="logger">诊断日志。</param>
    public MicrophoneCaptureSource(MMDevice? device = null, ILogger? logger = null)
        : base(device, logger)
    {
    }

    /// <inheritdoc />
    public override string Source => "mic";

    /// <inheritdoc />
    protected override bool IsLoopback => false;

    /// <inheritdoc />
    protected override byte SourceCode => AudioFrameCodec.SourceMic;
}
