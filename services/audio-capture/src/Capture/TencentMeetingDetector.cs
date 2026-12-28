namespace RealtimeCopilot.AudioCapture.Capture;

/// <summary>应用识别证据（联合进程名、路径、产品信息，不依赖单一硬编码名称）。</summary>
public sealed record AppMatch(bool Matched, int Score, string Confidence, IReadOnlyList<string> Signals);

/// <summary>腾讯会议桌面客户端与浏览器的启发式识别规则（纯逻辑，可单测）。</summary>
public static class TencentMeetingDetector
{
    private static readonly string[] ProcessNameSignals =
    [
        "wemeetapp",
        "wemeet",
        "tencentmeeting",
        "tencentmeetinghelper",
        "txmeeting",
        "txmeetinghelper",
    ];

    private static readonly string[] ProductSignals =
    [
        "腾讯会议",
        "tencent meeting",
        "wemeet",
    ];

    private static readonly string[] PathSignals =
    [
        "\\tencent\\wemeet\\",
        "\\tencent\\tencentmeeting\\",
        "\\tencent\\meeting\\",
    ];

    private static readonly HashSet<string> BrowserNames = new(StringComparer.OrdinalIgnoreCase)
    {
        "chrome",
        "msedge",
        "firefox",
        "brave",
        "opera",
        "vivaldi",
        "qqbrowser",
        "360se",
        "360chrome",
        "sogouexplorer",
        "quark",
    };

    /// <summary>判断一个进程是否属于腾讯会议客户端（进程名 / 路径 / 产品信息联合评分）。</summary>
    public static AppMatch Match(ProcessSnapshotItem process)
    {
        var signals = new List<string>();
        var score = 0;
        var name = process.ProcessName.Trim().ToLowerInvariant();
        var exe = process.ExecutableName?.Trim().ToLowerInvariant() ?? string.Empty;
        var path = process.AppPath?.Replace('/', '\\').ToLowerInvariant() ?? string.Empty;
        // 仅采信文件产品信息；DisplayName 可能只是进程名，不能单独作为产品证据。
        var product = (process.ProductName ?? string.Empty).ToLowerInvariant();

        if (ProcessNameSignals.Any(signal => name == signal || exe == $"{signal}.exe"))
        {
            score += 2;
            signals.Add("process_name");
        }

        if (PathSignals.Any(signal => path.Contains(signal, StringComparison.Ordinal)))
        {
            score += 3;
            signals.Add("executable_path");
        }

        if (ProductSignals.Any(signal => product.Contains(signal, StringComparison.Ordinal)))
        {
            score += 3;
            signals.Add("file_product_info");
        }

        var confidence = score >= 4 ? "high" : score >= 2 ? "medium" : "none";
        return new AppMatch(score >= 2, score, confidence, signals);
    }

    /// <summary>是否为已知浏览器进程。</summary>
    public static bool IsBrowser(ProcessSnapshotItem process) =>
        BrowserNames.Contains(process.ProcessName.Trim()) ||
        BrowserNames.Contains(Path.GetFileNameWithoutExtension(process.ExecutableName ?? string.Empty));

    /// <summary>腾讯会议进程树根：优先主程序名，否则取未被其他命中进程覆盖的最高层命中进程。</summary>
    public static int? SelectTencentRoot(
        IReadOnlyDictionary<int, ProcessSnapshotItem> processes,
        IReadOnlyDictionary<int, AppMatch> matches,
        IReadOnlySet<int> tencentPids)
    {
        var candidates = tencentPids
            .Where(matches.ContainsKey)
            .OrderByDescending(pid => IsPrimaryName(processes[pid]))
            .ThenBy(pid => Depth(pid, processes))
            .ThenBy(pid => pid)
            .ToList();
        return candidates.Count > 0 ? candidates[0] : tencentPids.OrderBy(pid => Depth(pid, processes)).Cast<int?>().FirstOrDefault();
    }

    private static bool IsPrimaryName(ProcessSnapshotItem process) =>
        process.ProcessName.Equals("WeMeetApp", StringComparison.OrdinalIgnoreCase) ||
        process.ProcessName.Equals("TencentMeeting", StringComparison.OrdinalIgnoreCase);

    private static int Depth(int pid, IReadOnlyDictionary<int, ProcessSnapshotItem> processes) =>
        ProcessInspector.Ancestors(pid, processes).Count;
}
