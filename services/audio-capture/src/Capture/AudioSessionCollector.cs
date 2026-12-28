using System.Runtime.Versioning;
using NAudio.CoreAudioApi;
using NAudio.CoreAudioApi.Interfaces;

namespace RealtimeCopilot.AudioCapture.Capture;

/// <summary>通过 Windows Core Audio Audio Session API 枚举当前渲染端点上的音频会话。</summary>
public static class AudioSessionCollector
{
    private const int MaxSessions = 512;

    /// <summary>读取所有活动播放端点上的音频会话（只读，不修改音量）。</summary>
    [SupportedOSPlatform("windows")]
    public static IReadOnlyList<RawAudioSession> Collect()
    {
        var results = new List<RawAudioSession>();
        try
        {
            using var enumerator = new MMDeviceEnumerator();
            foreach (var device in enumerator.EnumerateAudioEndPoints(DataFlow.Render, DeviceState.Active))
            {
                try
                {
                    CollectFromDevice(device, results);
                }
                catch (Exception exception) when (exception is not OutOfMemoryException)
                {
                    // 单个端点/会话异常不应中断整体发现。
                }
                finally
                {
                    try
                    {
                        device.Dispose();
                    }
                    catch (Exception)
                    {
                        // 忽略释放异常。
                    }
                }
            }
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // 音频服务不可用或无端点：返回空列表，由上层标记警告。
        }

        return results;
    }

    [SupportedOSPlatform("windows")]
    private static void CollectFromDevice(MMDevice device, List<RawAudioSession> results)
    {
        var manager = device.AudioSessionManager;
        try
        {
            var sessions = manager.Sessions;
            try
            {
                for (var index = 0; index < sessions.Count && results.Count < MaxSessions; index++)
                {
                    AudioSessionControl? session = null;
                    try
                    {
                        session = sessions[index];
                        results.Add(ReadSession(session, device));
                    }
                    catch (Exception exception) when (exception is not OutOfMemoryException)
                    {
                        // 会话在枚举期间过期：跳过。
                    }
                    finally
                    {
                        if (session is not null)
                        {
                            try
                            {
                                session.Dispose();
                            }
                            catch (Exception)
                            {
                                // 忽略释放异常。
                            }
                        }
                    }
                }
            }
            finally
            {
                try
                {
                    sessions.Dispose();
                }
                catch (Exception)
                {
                    // 忽略释放异常。
                }
            }
        }
        finally
        {
            try
            {
                manager.Dispose();
            }
            catch (Exception)
            {
                // 忽略释放异常。
            }
        }
    }

    [SupportedOSPlatform("windows")]
    private static RawAudioSession ReadSession(AudioSessionControl session, MMDevice device)
    {
        var processId = unchecked((int)session.GetProcessID);
        var state = session.State switch
        {
            AudioSessionState.AudioSessionStateActive => "active",
            AudioSessionState.AudioSessionStateInactive => "inactive",
            AudioSessionState.AudioSessionStateExpired => "expired",
            _ => "unknown",
        };

        var volume = 1f;
        var muted = false;
        try
        {
            var simple = session.SimpleAudioVolume;
            try
            {
                volume = simple.Volume;
                muted = simple.Mute;
            }
            finally
            {
                simple.Dispose();
            }
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // 会话音量不可读时保留默认值。
        }

        var peak = 0f;
        try
        {
            var meter = session.AudioMeterInformation;
            try
            {
                peak = meter.MasterPeakValue;
            }
            finally
            {
                meter.Dispose();
            }
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // 表计不可读时视为静音。
        }

        string? displayName = null;
        try
        {
            displayName = session.DisplayName;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // 某些会话 DisplayName 会抛异常。
        }

        return new RawAudioSession(
            session.GetSessionIdentifier,
            session.GetSessionInstanceIdentifier,
            processId,
            state,
            Math.Clamp(volume, 0f, 1f),
            muted,
            Math.Clamp(peak, 0f, 1f),
            session.IsSystemSoundsSession,
            device.ID,
            device.FriendlyName,
            string.IsNullOrWhiteSpace(displayName) ? null : displayName);
    }
}
