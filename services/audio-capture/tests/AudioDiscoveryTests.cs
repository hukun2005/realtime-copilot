using NAudio.CoreAudioApi;
using RealtimeCopilot.AudioCapture.Capture;

namespace RealtimeCopilot.AudioCapture.Tests;

public sealed class AudioDiscoveryTests
{
    private static ProcessSnapshotItem Process(
        int pid,
        int parentPid,
        string name,
        string? path = null,
        string? product = null,
        string? displayName = null,
        bool running = true) =>
        new(pid, parentPid, name, $"{name}.exe", path, displayName ?? product ?? name, product, null, null, null, running);

    private static RawAudioSession Session(
        int pid,
        string state = "inactive",
        float peak = 0f,
        string deviceId = "render-1") =>
        new($"session-{pid}", $"instance-{pid}", pid, state, 1f, false, peak, false, deviceId, "Speakers", null);

    private static readonly ProcessLoopbackSupport Supported = new(true, 20348, 26300, true, "process_loopback", null);
    private static readonly ProcessLoopbackSupport Unsupported = new(false, 20348, 19044, false, "windows_build_too_old", "build too old");

    private static Dictionary<int, ProcessSnapshotItem> TencentTree() => new()
    {
        [100] = Process(100, 0, "WeMeetApp", @"C:\Program Files\Tencent\WeMeet\WeMeetApp.exe", "腾讯会议", "腾讯会议"),
        [101] = Process(101, 100, "WMExternal", @"C:\Program Files\Tencent\WeMeet\3.46.11.413\WMExternal.exe", "腾讯会议", "腾讯会议"),
        [102] = Process(102, 101, "AudioHelper", @"C:\Program Files\Tencent\WeMeet\3.46.11.413\AudioHelper.exe", null),
    };

    private static AudioDiscoverySnapshot Build(
        IReadOnlyDictionary<int, ProcessSnapshotItem> processes,
        IReadOnlyList<RawAudioSession> sessions,
        ProcessLoopbackSupport? support = null)
    {
        var devices = new List<AudioDeviceDescriptor>
        {
            new("render-1", "Speakers", "speaker", "playback", "active", true, true, [new AudioFormatInfo(48000, 2, 32)], 1),
        };
        return AudioDiscovery.BuildSnapshot(devices, processes, sessions, support ?? Supported, 1, 1, supported: true);
    }

    [Fact]
    public void TencentDetector_CombinesPathAndProductInfo()
    {
        var byPathAndProduct = Process(1, 0, "random-name", @"C:\Program Files\Tencent\WeMeet\WeMeetApp.exe", "腾讯会议");
        var match = TencentMeetingDetector.Match(byPathAndProduct);

        Assert.True(match.Matched);
        Assert.Equal("high", match.Confidence);
        Assert.Contains("executable_path", match.Signals);
        Assert.Contains("file_product_info", match.Signals);
    }

    [Fact]
    public void TencentDetector_NameAloneIsMediumConfidence_AndUnrelatedDoesNotMatch()
    {
        var nameOnly = TencentMeetingDetector.Match(Process(2, 0, "WeMeetApp"));
        Assert.True(nameOnly.Matched);
        Assert.Equal("medium", nameOnly.Confidence);
        Assert.Contains("process_name", nameOnly.Signals);

        var unrelated = TencentMeetingDetector.Match(Process(3, 0, "notepad", @"C:\Windows\System32\notepad.exe", "Notepad"));
        Assert.False(unrelated.Matched);
        Assert.Equal("none", unrelated.Confidence);
    }

    [Fact]
    public void ProcessInspector_BuildsDescendantsAndAncestorsWithCycleSafety()
    {
        var processes = TencentTree();

        var descendants = ProcessInspector.Descendants(100, processes);
        Assert.Contains(101, descendants);
        Assert.Contains(102, descendants);
        Assert.DoesNotContain(100, descendants);

        var ancestors = ProcessInspector.Ancestors(102, processes);
        Assert.Equal([101, 100], ancestors);

        var cyclic = new Dictionary<int, ProcessSnapshotItem>
        {
            [1] = Process(1, 2, "a"),
            [2] = Process(2, 1, "b"),
        };
        Assert.Empty(ProcessInspector.Descendants(1, new Dictionary<int, ProcessSnapshotItem> { [1] = Process(1, 1, "self") }));
        Assert.Equal([2], ProcessInspector.Ancestors(1, cyclic));
    }

    [Fact]
    public void BuildSnapshot_ReportsNotFoundWhenAbsent()
    {
        var snapshot = Build(new Dictionary<int, ProcessSnapshotItem>(), []);

        Assert.Equal("NOT_FOUND", snapshot.TencentMeeting.State);
        Assert.False(snapshot.TencentMeeting.AppFound);
        Assert.False(snapshot.TencentMeeting.CaptureAvailable);
        Assert.Empty(snapshot.Applications);
    }

    [Fact]
    public void BuildSnapshot_ReportsAppFoundWithoutSession()
    {
        var snapshot = Build(TencentTree(), []);

        Assert.Equal("APP_FOUND", snapshot.TencentMeeting.State);
        Assert.True(snapshot.TencentMeeting.AppFound);
        Assert.Equal(100, snapshot.TencentMeeting.RootProcessId);
        Assert.Equal(3, snapshot.TencentMeeting.Processes.Count);
        Assert.False(snapshot.TencentMeeting.SessionFound);
        Assert.False(snapshot.TencentMeeting.Capturing);
        Assert.False(snapshot.TencentMeeting.DataReceived);
    }

    [Fact]
    public void BuildSnapshot_MapsChildProcessSessionToTencentRoot()
    {
        var snapshot = Build(TencentTree(), [Session(102, "inactive")]);

        Assert.Equal("SESSION_FOUND", snapshot.TencentMeeting.State);
        Assert.True(snapshot.TencentMeeting.SessionFound);
        Assert.False(snapshot.TencentMeeting.AudioActive);
        var session = Assert.Single(snapshot.AudioSessions);
        Assert.True(session.IsTencentMeeting);
        Assert.Equal(100, session.RootProcessId);
        Assert.Equal("tencent_meeting", session.Attribution);
        var app = Assert.Single(snapshot.Applications);
        Assert.Equal("tencent:100", app.SourceId);
        Assert.Equal(100, app.CaptureProcessId);
        Assert.Equal(100, app.ProcessId);
        Assert.Contains(102, app.RelatedProcessIds);
        Assert.Equal("inactive", app.SessionState);
    }

    [Fact]
    public void BuildSnapshot_AudioActiveWithSupportIsCaptureAvailable()
    {
        var snapshot = Build(TencentTree(), [Session(101, "active", 0.4f)]);
        var tencent = snapshot.TencentMeeting;

        Assert.Equal("CAPTURE_AVAILABLE", tencent.State);
        Assert.True(tencent.AudioActive);
        Assert.True(tencent.CaptureAvailable);
        Assert.True(tencent.ProcessLoopbackSupported);
        Assert.Equal("active", Assert.Single(snapshot.Applications).SessionState);
    }

    [Fact]
    public void BuildSnapshot_AudioActiveWithoutSupportIsOnlyAudioActive()
    {
        var snapshot = Build(TencentTree(), [Session(101, "active", 0.4f)], Unsupported);

        Assert.Equal("AUDIO_ACTIVE", snapshot.TencentMeeting.State);
        Assert.True(snapshot.TencentMeeting.AudioActive);
        Assert.False(snapshot.TencentMeeting.CaptureAvailable);
        Assert.False(snapshot.TencentMeeting.ProcessLoopbackSupported);
        Assert.Contains(snapshot.Warnings, warning => warning.Contains("process loopback unavailable"));
    }

    [Fact]
    public void BuildSnapshot_ActiveStateWithoutPeakIsNotAudioActive()
    {
        var snapshot = Build(TencentTree(), [Session(101, "active", 0f)]);

        Assert.Equal("SESSION_FOUND", snapshot.TencentMeeting.State);
        Assert.False(snapshot.TencentMeeting.AudioActive);
    }

    [Fact]
    public void BuildSnapshot_BrowserSessionIsLabeledBrowserLevelNotTencent()
    {
        var processes = new Dictionary<int, ProcessSnapshotItem>
        {
            [200] = Process(200, 0, "chrome", @"C:\Program Files\Google\Chrome\Application\chrome.exe", "Google Chrome"),
            [201] = Process(201, 200, "chrome", @"C:\Program Files\Google\Chrome\Application\chrome.exe", "Google Chrome"),
        };
        var snapshot = Build(processes, [Session(201, "active", 0.2f)]);

        Assert.Equal("NOT_FOUND", snapshot.TencentMeeting.State);
        Assert.True(snapshot.Browser.Detected);
        var session = Assert.Single(snapshot.Browser.Sessions);
        Assert.False(session.IsTencentMeeting);
        Assert.True(session.IsBrowser);
        Assert.Equal(200, session.RootProcessId);
        Assert.Equal("browser_level", session.Attribution);
        var app = Assert.Single(snapshot.Applications);
        Assert.Equal("browser:200", app.SourceId);
        Assert.True(app.IsBrowser);
        Assert.Equal("browser_level", app.Attribution);
        Assert.Contains("无法隔离", snapshot.Browser.Note);
    }

    [Fact]
    public void DeviceCatalog_MapsAllDeviceStates()
    {
        if (!OperatingSystem.IsWindows())
        {
            return;
        }

        Assert.Equal("active", DeviceCatalog.MapState(DeviceState.Active));
        Assert.Equal("disabled", DeviceCatalog.MapState(DeviceState.Disabled));
        Assert.Equal("not_present", DeviceCatalog.MapState(DeviceState.NotPresent));
        Assert.Equal("unplugged", DeviceCatalog.MapState(DeviceState.Unplugged));
    }

    [Fact]
    public void ProcessLoopbackSupport_IsConsistentWithPlatform()
    {
        var support = ProcessLoopbackProbe.DetectSupport();

        Assert.Equal(ProcessLoopbackProbe.MinimumBuild, support.MinimumBuild);
        if (!OperatingSystem.IsWindows())
        {
            Assert.False(support.Supported);
            Assert.Equal("unavailable", support.Mode);
            Assert.NotNull(support.Reason);
        }
        else
        {
            Assert.Equal(support.Supported, support.WindowsBuild >= ProcessLoopbackProbe.MinimumBuild && support.ApiPresent);
        }
    }
}
