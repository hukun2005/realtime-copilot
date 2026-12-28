using System.Runtime.Versioning;
using NAudio.CoreAudioApi;

namespace RealtimeCopilot.AudioCapture.Capture;

/// <summary>设备变化原因。</summary>
public sealed record AudioDeviceChange(string Kind, string? DeviceId, string? Flow, string? Detail, long Timestamp);

/// <summary>
/// 基于 Core Audio 通知客户端（MMDeviceNotificationClient）的设备变化监听：
/// 插入/拔出/状态变化/默认设备切换/属性变化，250ms 防抖合并，避免事件风暴。
/// 仅在 Windows 上实例化；Dispose 时注销事件并释放 COM 对象。
/// </summary>
[SupportedOSPlatform("windows")]
public sealed class AudioDeviceWatcher : IDisposable
{
    private const int DebounceMs = 250;
    private readonly MMDeviceEnumerator _enumerator;
    private readonly MMDeviceNotificationClient _client;
    private readonly Timer _timer;
    private readonly object _gate = new();
    private AudioDeviceChange? _pending;
    private bool _disposed;

    /// <summary>创建监听器并注册事件；调用方负责 Dispose。</summary>
    public AudioDeviceWatcher()
    {
        _enumerator = new MMDeviceEnumerator();
        _client = _enumerator.CreateNotificationClient(false);
        _client.DeviceAdded += OnDeviceAdded;
        _client.DeviceRemoved += OnDeviceRemoved;
        _client.DeviceStateChanged += OnDeviceStateChanged;
        _client.DefaultDeviceChanged += OnDefaultDeviceChanged;
        _client.PropertyValueChanged += OnPropertyValueChanged;
        _timer = new Timer(OnTimer, null, Timeout.Infinite, Timeout.Infinite);
    }

    /// <summary>防抖后的设备变化事件（线程池线程触发）。</summary>
    public event Action<AudioDeviceChange>? Changed;

    /// <summary>最近一次变化（便于同步读取/诊断）。</summary>
    public AudioDeviceChange? LastChange { get; private set; }

    /// <inheritdoc />
    public void Dispose()
    {
        if (_disposed)
        {
            return;
        }

        _disposed = true;
        _client.DeviceAdded -= OnDeviceAdded;
        _client.DeviceRemoved -= OnDeviceRemoved;
        _client.DeviceStateChanged -= OnDeviceStateChanged;
        _client.DefaultDeviceChanged -= OnDefaultDeviceChanged;
        _client.PropertyValueChanged -= OnPropertyValueChanged;
        _timer.Dispose();
        try
        {
            _client.Dispose();
        }
        catch (Exception)
        {
            // 忽略释放异常。
        }

        try
        {
            _enumerator.Dispose();
        }
        catch (Exception)
        {
            // 忽略释放异常。
        }
    }

    private void OnDeviceAdded(object? sender, DeviceNotificationEventArgs args) =>
        Queue(new AudioDeviceChange("device_added", args.DeviceId, null, null, Now()));

    private void OnDeviceRemoved(object? sender, DeviceNotificationEventArgs args) =>
        Queue(new AudioDeviceChange("device_removed", args.DeviceId, null, null, Now()));

    private void OnDeviceStateChanged(object? sender, DeviceStateChangedEventArgs args) =>
        Queue(new AudioDeviceChange("device_state_changed", args.DeviceId, null, args.NewState.ToString(), Now()));

    private void OnDefaultDeviceChanged(object? sender, DefaultDeviceChangedEventArgs args) =>
        Queue(new AudioDeviceChange("default_device_changed", null, args.Flow.ToString(), args.Role.ToString(), Now()));

    private void OnPropertyValueChanged(object? sender, DevicePropertyChangedEventArgs args) =>
        Queue(new AudioDeviceChange("property_changed", args.DeviceId, null, null, Now()));

    private static long Now() => DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();

    private void Queue(AudioDeviceChange change)
    {
        if (_disposed)
        {
            return;
        }

        lock (_gate)
        {
            // 同一防抖窗口内保留最新变化；默认设备变化优先保留 Kind，避免被短时间内的状态变化淹没。
            _pending = _pending is { Kind: "default_device_changed" } && change.Kind != "default_device_changed"
                ? _pending with { DeviceId = change.DeviceId ?? _pending.DeviceId, Detail = change.Detail ?? _pending.Detail, Timestamp = change.Timestamp }
                : change;
        }

        try
        {
            _timer.Change(DebounceMs, Timeout.Infinite);
        }
        catch (ObjectDisposedException)
        {
            // 已在释放流程中。
        }
    }

    private void OnTimer(object? state)
    {
        AudioDeviceChange? change;
        lock (_gate)
        {
            change = _pending;
            _pending = null;
        }

        if (change is null || _disposed)
        {
            return;
        }

        LastChange = change;
        Changed?.Invoke(change);
    }
}
