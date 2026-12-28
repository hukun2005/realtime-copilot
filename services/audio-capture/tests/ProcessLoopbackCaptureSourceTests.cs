using System.Runtime.Versioning;
using System.Text.Json;
using RealtimeCopilot.AudioCapture.Audio;
using RealtimeCopilot.AudioCapture.Capture;
using RealtimeCopilot.AudioCapture.Control;

namespace RealtimeCopilot.AudioCapture.Tests;

public sealed class ProcessLoopbackCaptureSourceTests
{
    [Fact]
    public async Task StartAsync_FailsWithStableCode_WhenTargetIsMissingOrUnsupported()
    {
        if (!OperatingSystem.IsWindows())
        {
            // 非 Windows 平台由 ProcessLoopbackProbe.DetectSupport 的单测覆盖。
            return;
        }

        await StartAsyncOnWindowsAsync();
    }

    [SupportedOSPlatform("windows")]
    private static async Task StartAsyncOnWindowsAsync()
    {
        if (!ProcessLoopbackProbe.DetectSupport().Supported)
        {
            var source = new ProcessLoopbackCaptureSource(1234);
            var unsupported = await Assert.ThrowsAsync<CaptureFailedException>(() => source.StartAsync(CancellationToken.None));
            Assert.Equal("process_loopback_unsupported", unsupported.Code);
            return;
        }

        // 不存在的 PID 必须在打开任何音频流之前返回 process_not_found。
        var missing = new ProcessLoopbackCaptureSource(int.MaxValue - 7);
        var failed = await Assert.ThrowsAsync<CaptureFailedException>(() => missing.StartAsync(CancellationToken.None));
        Assert.Equal("process_not_found", failed.Code);
        await missing.DisposeAsync();
    }

    [Fact]
    public void AudioStatusReport_SerializesCaptureSourceAndFallbackWithoutBreakingLegacyFields()
    {
        var report = new AudioStatusReport(
            "capturing",
            "loopback",
            "device-1",
            "loopback",
            1234,
            null,
            null,
            new CaptureSourceMetadataReport(
                "process:1234",
                "process_loopback",
                "process_loopback",
                1234,
                "WeMeetApp",
                null,
                null,
                1234,
                "capturing"),
            new CaptureFallbackReport(true, "process", "loopback", "process exited", "process_exited"));

        var json = JsonSerializer.Serialize(report, Protocol.ProtocolCodec.Options);
        using var document = JsonDocument.Parse(json);
        var root = document.RootElement;
        Assert.Equal("capturing", root.GetProperty("state").GetString());
        Assert.Equal("loopback", root.GetProperty("mode").GetString());
        Assert.Equal("process:1234", root.GetProperty("captureSource").GetProperty("sourceId").GetString());
        Assert.Equal("process_loopback", root.GetProperty("captureSource").GetProperty("captureMode").GetString());
        Assert.True(root.GetProperty("fallback").GetProperty("used").GetBoolean());
        Assert.Equal("process_exited", root.GetProperty("fallback").GetProperty("code").GetString());
    }

    [Fact]
    public void AudioStatusReport_OmitsNewFieldsWhenLegacyReportIsUsed()
    {
        var legacy = new AudioStatusReport("capturing", "loopback", null, "loopback", 1);
        var json = JsonSerializer.Serialize(legacy, Protocol.ProtocolCodec.Options);
        using var document = JsonDocument.Parse(json);
        Assert.False(document.RootElement.TryGetProperty("captureSource", out _));
        Assert.False(document.RootElement.TryGetProperty("fallback", out _));
    }
}
