using System.Diagnostics;

namespace RealtimeCopilot.AudioCapture.Capture;

/// <summary>Windows 音频设备、应用会话与腾讯会议识别的一次性发现服务。</summary>
public static class AudioDiscovery
{
    /// <summary>音频会话峰值高于该阈值才视为“正在产生声音”。</summary>
    public const float AudioActivePeakThreshold = 0.0005f;

    private const string BrowserAttributionNote = "浏览器级音频：仅能识别/采集整个浏览器的输出，无法隔离腾讯会议标签页，不能标记为腾讯会议独立音频。";

    /// <summary>执行一次真实扫描（设备 + 进程 + 音频会话 + 进程级能力）。</summary>
    public static AudioDiscoverySnapshot Scan()
    {
        var stopwatch = Stopwatch.StartNew();
        var scannedAt = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        if (!OperatingSystem.IsWindows())
        {
            stopwatch.Stop();
            var unsupported = new ProcessLoopbackSupport(false, ProcessLoopbackProbe.MinimumBuild, 0, false, "unavailable", "audio discovery is only available on Windows");
            return BuildSnapshot([], new Dictionary<int, ProcessSnapshotItem>(), [], unsupported, scannedAt, (int)stopwatch.ElapsedMilliseconds, supported: false);
        }

        var devices = DeviceCatalog.DiscoverDevices();
        var processes = ProcessInspector.Snapshot();
        var sessions = AudioSessionCollector.Collect();
        var support = ProcessLoopbackProbe.DetectSupport();
        stopwatch.Stop();
        return BuildSnapshot(devices, processes, sessions, support, scannedAt, (int)stopwatch.ElapsedMilliseconds, supported: true);
    }

    /// <summary>纯映射逻辑：把设备/进程/会话组合为应用、腾讯会议与浏览器视图（可单测）。</summary>
    public static AudioDiscoverySnapshot BuildSnapshot(
        IReadOnlyList<AudioDeviceDescriptor> devices,
        IReadOnlyDictionary<int, ProcessSnapshotItem> processes,
        IReadOnlyList<RawAudioSession> rawSessions,
        ProcessLoopbackSupport support,
        long scannedAt,
        int durationMs,
        bool supported)
    {
        var warnings = new List<string>();
        if (!supported)
        {
            warnings.Add("audio discovery is only available on Windows");
        }

        if (devices.Count == 0)
        {
            warnings.Add("no audio endpoints were discovered");
        }
        else if (!devices.Any(device => device.Direction == "playback" && device.IsAvailable))
        {
            warnings.Add("no active playback device found");
        }

        if (!support.Supported && !string.IsNullOrWhiteSpace(support.Reason))
        {
            warnings.Add($"process loopback unavailable: {support.Reason}");
        }

        var matches = new Dictionary<int, AppMatch>();
        var directTencent = new HashSet<int>();
        foreach (var process in processes.Values)
        {
            var match = TencentMeetingDetector.Match(process);
            if (match.Matched)
            {
                matches[process.ProcessId] = match;
                directTencent.Add(process.ProcessId);
            }
        }

        var tencentPids = new HashSet<int>(directTencent);
        foreach (var root in directTencent)
        {
            foreach (var child in ProcessInspector.Descendants(root, processes))
            {
                tencentPids.Add(child);
            }
        }

        var tencentRoot = TencentMeetingDetector.SelectTencentRoot(processes, matches, tencentPids);
        var sessions = rawSessions
            .Where(session => session.State != "expired" || session.ProcessId > 0)
            .Select(session => MapSession(session, processes, tencentPids, tencentRoot))
            .ToList();

        var applications = BuildApplications(processes, sessions, tencentPids);
        var tencentSessions = sessions.Where(session => session.IsTencentMeeting).ToList();
        var appFound = tencentPids.Count > 0;
        var sessionFound = tencentSessions.Count > 0;
        var audioActive = tencentSessions.Any(IsSessionAudible);
        var captureAvailable = appFound && support.Supported;

        var state = !appFound
            ? "NOT_FOUND"
            : audioActive && captureAvailable
                ? "CAPTURE_AVAILABLE"
                : audioActive
                    ? "AUDIO_ACTIVE"
                    : sessionFound
                        ? "SESSION_FOUND"
                        : "APP_FOUND";

        var tencentProcesses = tencentPids
            .OrderBy(pid => pid == tencentRoot ? 0 : 1)
            .ThenBy(pid => pid)
            .Take(64)
            .Select(pid => processes.TryGetValue(pid, out var item) ? item : SyntheticProcess(pid))
            .ToList();

        var tencent = new TencentMeetingAudioReport(
            state,
            null,
            null,
            appFound,
            sessionFound,
            audioActive,
            captureAvailable,
            Capturing: false,
            DataReceived: false,
            ProcessLoopbackSupported: support.Supported,
            RootProcessId: tencentRoot,
            CaptureProcessId: tencentRoot,
            tencentProcesses,
            tencentSessions,
            Note: null);

        var browserSessions = sessions.Where(session => session.IsBrowser).ToList();
        var browser = new BrowserAudioReport(
            browserSessions.Count > 0,
            browserSessions,
            BrowserAttributionNote);

        return new AudioDiscoverySnapshot(
            supported,
            "windows",
            support.WindowsBuild,
            scannedAt,
            durationMs,
            support,
            devices,
            applications,
            sessions,
            tencent,
            browser,
            warnings);
    }

    private static AudioSessionInfo MapSession(
        RawAudioSession session,
        IReadOnlyDictionary<int, ProcessSnapshotItem> processes,
        IReadOnlySet<int> tencentPids,
        int? tencentRoot)
    {
        var pid = session.ProcessId;
        var process = processes.TryGetValue(pid, out var found) ? found : SyntheticProcess(pid);
        var isTencent = pid > 0 && tencentPids.Contains(pid);
        int? browserRoot = null;
        if (!isTencent && pid > 0)
        {
            browserRoot = FindBrowserRoot(process, processes);
        }

        var isBrowser = browserRoot is not null;
        var rootPid = isTencent ? tencentRoot ?? pid : browserRoot ?? pid;
        var attribution = isTencent ? "tencent_meeting" : isBrowser ? "browser_level" : "application";
        return new AudioSessionInfo(
            session.SessionId,
            session.SessionInstanceId,
            pid,
            rootPid,
            process.ProcessName,
            process.AppPath,
            session.DisplayName,
            session.State,
            session.Volume,
            session.Muted,
            session.PeakLevel,
            session.IsSystemSounds,
            session.DeviceId,
            session.DeviceName,
            isTencent,
            isBrowser,
            attribution);
    }

    private static List<AudioApplicationInfo> BuildApplications(
        IReadOnlyDictionary<int, ProcessSnapshotItem> processes,
        IReadOnlyList<AudioSessionInfo> sessions,
        IReadOnlySet<int> tencentPids)
    {
        var groups = new Dictionary<string, List<AudioSessionInfo>>(StringComparer.Ordinal);
        foreach (var session in sessions)
        {
            var key = session.IsTencentMeeting
                ? $"tencent:{session.RootProcessId}"
                : session.IsBrowser
                    ? $"browser:{session.RootProcessId}"
                    : $"app:{session.ProcessId}";
            if (!groups.TryGetValue(key, out var list))
            {
                list = [];
                groups[key] = list;
            }

            list.Add(session);
        }

        var result = new List<AudioApplicationInfo>(groups.Count);
        foreach (var (key, grouped) in groups)
        {
            var first = grouped[0];
            var representativePid = first.IsTencentMeeting || first.IsBrowser ? first.RootProcessId : first.ProcessId;
            var process = processes.TryGetValue(representativePid, out var found) ? found : SyntheticProcess(representativePid);
            var sessionState = grouped.Any(item => item.State == "active")
                ? "active"
                : grouped.Any(item => item.State == "inactive")
                    ? "inactive"
                    : grouped.Any(item => item.State == "expired")
                        ? "expired"
                        : "unknown";
            IReadOnlyList<int> related = first.IsTencentMeeting
                ? tencentPids.OrderBy(pid => pid).Take(64).ToList()
                : first.IsBrowser
                    ? new[] { representativePid }
                        .Concat(ProcessInspector.Descendants(representativePid, processes))
                        .Take(64)
                        .ToList()
                    : [first.ProcessId];

            var sourceId = first.IsTencentMeeting
                ? $"tencent:{first.RootProcessId}"
                : first.IsBrowser
                    ? $"browser:{first.RootProcessId}"
                    : $"app:{first.ProcessId}";
            var attribution = first.IsTencentMeeting ? "tencent_meeting" : first.IsBrowser ? "browser_level" : "application";
            result.Add(new AudioApplicationInfo(
                sourceId,
                representativePid,
                first.RootProcessId,
                first.RootProcessId,
                process.ProcessName,
                process.AppPath,
                process.DisplayName ?? process.ProcessName,
                process.ProductName,
                process.StartedAtMs,
                process.IsRunning,
                HasAudioSession: true,
                sessionState,
                grouped.Max(item => item.PeakLevel),
                grouped.Average(item => item.Volume),
                grouped.All(item => item.Muted),
                first.IsTencentMeeting,
                first.IsBrowser,
                attribution,
                related));
        }

        return result
            .OrderByDescending(item => item.IsTencentMeeting)
            .ThenByDescending(item => item.IsBrowser)
            .ThenByDescending(item => item.SessionState == "active")
            .ThenByDescending(item => item.PeakLevel)
            .ThenBy(item => item.DisplayName, StringComparer.OrdinalIgnoreCase)
            .Take(256)
            .ToList();
    }

    private static int? FindBrowserRoot(ProcessSnapshotItem process, IReadOnlyDictionary<int, ProcessSnapshotItem> processes)
    {
        // 浏览器有主进程 + 渲染/音频子进程；优先归并到最高层浏览器进程，表示浏览器级音频。
        foreach (var ancestorPid in ProcessInspector.Ancestors(process.ProcessId, processes))
        {
            if (processes.TryGetValue(ancestorPid, out var ancestor) && TencentMeetingDetector.IsBrowser(ancestor))
            {
                return ancestorPid;
            }
        }

        return TencentMeetingDetector.IsBrowser(process) ? process.ProcessId : null;
    }

    private static bool IsSessionAudible(AudioSessionInfo session) =>
        session.State == "active" && session.PeakLevel > AudioActivePeakThreshold;

    private static ProcessSnapshotItem SyntheticProcess(int pid) =>
        new(
            pid,
            0,
            pid == 0 ? "System Sounds" : $"pid-{pid}",
            null,
            null,
            pid == 0 ? "System Sounds" : $"pid-{pid}",
            null,
            null,
            null,
            null,
            IsRunning: false);
}
