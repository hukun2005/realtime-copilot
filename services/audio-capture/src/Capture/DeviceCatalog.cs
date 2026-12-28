using NAudio.CoreAudioApi;

namespace RealtimeCopilot.AudioCapture.Capture;

/// <summary>一个可选的音频端点。</summary>
/// <param name="Id">系统设备 ID（WASAPI endpoint id）。</param>
/// <param name="FriendlyName">用户可见名称。</param>
/// <param name="Flow">来源：<c>loopback</c> 表示渲染设备，<c>mic</c> 表示采集设备。</param>
public sealed record AudioDeviceInfo(string Id, string FriendlyName, string Flow);

/// <summary>WASAPI 设备枚举。</summary>
/// <remarks>Phase 1 只枚举设备，不打开任何流；采集在 Phase 2 实现。</remarks>
public static class DeviceCatalog
{
    [System.Runtime.Versioning.SupportedOSPlatform("windows")]
    private static readonly Lazy<MMDeviceEnumerator> Enumerator = new(() => new MMDeviceEnumerator());

    /// <summary>当前默认端点的 ID。</summary>
    /// <param name="flow">数据流向。</param>
    /// <returns>端点 ID；不可用时为 <c>null</c>。</returns>
    [System.Runtime.Versioning.SupportedOSPlatform("windows")]
    public static string? DefaultId(NAudio.CoreAudioApi.DataFlow flow)
    {
        if (!OperatingSystem.IsWindows())
        {
            return null;
        }

        try
        {
            return Enumerator.Value.GetDefaultAudioEndpoint(flow, NAudio.CoreAudioApi.Role.Multimedia).ID;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return null;
        }
    }

    /// <summary>读取默认播放端点的 ID 与名称（仅用于状态元数据，不参与打开流）。</summary>
    /// <returns>默认端点信息；不可用时为 (null, null)。</returns>
    [System.Runtime.Versioning.SupportedOSPlatform("windows")]
    public static (string? Id, string? Name) DefaultLoopback()
    {
        if (!OperatingSystem.IsWindows())
        {
            return (null, null);
        }

        try
        {
            using var enumerator = new MMDeviceEnumerator();
            using var device = enumerator.GetDefaultAudioEndpoint(DataFlow.Render, Role.Multimedia);
            return (device.ID, device.FriendlyName);
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return (null, null);
        }
    }

    /// <summary>按设备 ID 解析 WASAPI 端点。</summary>
    /// <param name="deviceId">设备 ID；为空时返回 <c>null</c>（表示系统默认设备）。</param>
    /// <param name="flow">数据流向。</param>
    /// <returns>端点对象；找不到时返回 <c>null</c>。</returns>
    [System.Runtime.Versioning.SupportedOSPlatform("windows")]
    public static NAudio.CoreAudioApi.MMDevice? Resolve(string? deviceId, NAudio.CoreAudioApi.DataFlow flow)
    {
        if (string.IsNullOrWhiteSpace(deviceId) || !OperatingSystem.IsWindows())
        {
            return null;
        }

        try
        {
            // 枚举器必须活到设备使用结束：提前 Dispose 会让返回的 MMDevice 失效，
            // 用它打开采集会得到静音流。
            return Enumerator.Value.EnumerateAudioEndPoints(flow, DeviceState.Active)
                .FirstOrDefault(device => string.Equals(device.ID, deviceId, StringComparison.Ordinal));
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return null;
        }
    }

    /// <summary>
    /// 枚举全部端点（含禁用/未插入/已拔出），返回统一设备模型：
    /// 默认播放/录音标记、设备状态、可用性与混音格式。
    /// </summary>
    public static IReadOnlyList<AudioDeviceDescriptor> DiscoverDevices()
    {
        if (!OperatingSystem.IsWindows())
        {
            return [];
        }

        var now = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        try
        {
            using var enumerator = new MMDeviceEnumerator();
            var devices = new List<AudioDeviceDescriptor>();
            foreach (var flow in new[] { DataFlow.Render, DataFlow.Capture })
            {
                var defaultId = SafeDefaultId(enumerator, flow);
                var direction = flow == DataFlow.Render ? "playback" : "recording";
                var type = flow == DataFlow.Render ? "speaker" : "microphone";
                foreach (var device in enumerator.EnumerateAudioEndPoints(flow, DeviceState.All))
                {
                    try
                    {
                        var state = MapState(device.State);
                        var formats = state == "active" ? ReadFormats(device) : [];
                        devices.Add(new AudioDeviceDescriptor(
                            device.ID,
                            device.FriendlyName,
                            type,
                            direction,
                            state,
                            string.Equals(device.ID, defaultId, StringComparison.Ordinal),
                            state == "active",
                            formats,
                            now));
                    }
                    catch (Exception exception) when (exception is not OutOfMemoryException)
                    {
                        // 单个端点异常不应中断整体发现。
                    }
                    finally
                    {
                        device.Dispose();
                    }
                }
            }

            return devices;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return [];
        }
    }

    /// <summary>把 NAudio 设备状态映射为稳定字符串。</summary>
    [System.Runtime.Versioning.SupportedOSPlatform("windows")]
    public static string MapState(DeviceState state) => state switch
    {
        DeviceState.Active => "active",
        DeviceState.Disabled => "disabled",
        DeviceState.NotPresent => "not_present",
        DeviceState.Unplugged => "unplugged",
        _ => "unknown",
    };

    [System.Runtime.Versioning.SupportedOSPlatform("windows")]
    private static string? SafeDefaultId(MMDeviceEnumerator enumerator, DataFlow flow)
    {
        try
        {
            return enumerator.GetDefaultAudioEndpoint(flow, Role.Multimedia).ID;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return null;
        }
    }

    [System.Runtime.Versioning.SupportedOSPlatform("windows")]
    private static IReadOnlyList<AudioFormatInfo> ReadFormats(NAudio.CoreAudioApi.MMDevice device)
    {
        try
        {
            using var client = device.CreateAudioClient();
            var format = client.MixFormat;
            return [new AudioFormatInfo(format.SampleRate, format.Channels, format.BitsPerSample)];
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return [];
        }
    }

    /// <summary>列出当前活动端点。</summary>
    /// <returns>设备列表；非 Windows 平台或枚举失败时返回空列表。</returns>
    public static IReadOnlyList<AudioDeviceInfo> List()
    {
        if (!OperatingSystem.IsWindows())
        {
            return [];
        }

        try
        {
            using var enumerator = new MMDeviceEnumerator();
            var devices = new List<AudioDeviceInfo>();
            foreach (var (flow, label) in new[] { (DataFlow.Render, "loopback"), (DataFlow.Capture, "mic") })
            {
                foreach (var device in enumerator.EnumerateAudioEndPoints(flow, DeviceState.Active))
                {
                    devices.Add(new AudioDeviceInfo(device.ID, device.FriendlyName, label));
                }
            }

            return devices;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // 设备枚举失败不应让进程崩溃；Phase 2 会把它变成可上报的错误状态。
            return [];
        }
    }
}
