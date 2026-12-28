using System.Diagnostics;
using System.Runtime.InteropServices;

namespace RealtimeCopilot.AudioCapture.Capture;

/// <summary>进程快照与父子关系查询（Toolhelp32 + 只读进程信息）。</summary>
public static class ProcessInspector
{
    private const uint Th32csSnapProcess = 0x00000002;

    /// <summary>采集当前全部进程快照；无权限读取路径的进程保留 PID/名称/父 PID。</summary>
    public static IReadOnlyDictionary<int, ProcessSnapshotItem> Snapshot()
    {
        var result = new Dictionary<int, ProcessSnapshotItem>();
        if (!OperatingSystem.IsWindows())
        {
            return result;
        }

        var raw = EnumerateToolhelp();
        foreach (var (pid, parentPid, exeName) in raw)
        {
            var processName = Path.GetFileNameWithoutExtension(exeName);
            string? path = null;
            long? startedAt = null;
            try
            {
                using var process = Process.GetProcessById(pid);
                if (!process.HasExited)
                {
                    try
                    {
                        path = process.MainModule?.FileName;
                    }
                    catch (Exception exception) when (exception is not OutOfMemoryException)
                    {
                        // 系统/受保护进程或权限不足：保留无路径条目。
                    }

                    try
                    {
                        startedAt = new DateTimeOffset(process.StartTime).ToUnixTimeMilliseconds();
                    }
                    catch (Exception exception) when (exception is not OutOfMemoryException)
                    {
                        // 忽略启动时间不可读。
                    }
                }
            }
            catch (Exception exception) when (exception is not OutOfMemoryException)
            {
                // 进程可能刚好退出：仍保留快照条目并标记为非运行。
            }

            string? productName = null;
            string? displayName = null;
            string? companyName = null;
            string? fileVersion = null;
            if (!string.IsNullOrWhiteSpace(path))
            {
                try
                {
                    var info = FileVersionInfo.GetVersionInfo(path);
                    productName = TrimOrNull(info.ProductName);
                    displayName = TrimOrNull(info.FileDescription);
                    companyName = TrimOrNull(info.CompanyName);
                    fileVersion = TrimOrNull(info.FileVersion);
                }
                catch (Exception exception) when (exception is not OutOfMemoryException)
                {
                    // 版本信息不可读不影响识别。
                }
            }

            var running = IsAlive(pid);
            var fallbackName = string.IsNullOrWhiteSpace(processName) ? exeName : processName;
            result[pid] = new ProcessSnapshotItem(
                pid,
                parentPid,
                fallbackName,
                TrimOrNull(exeName),
                path,
                displayName ?? productName ?? fallbackName,
                productName,
                companyName,
                fileVersion,
                startedAt,
                running);
        }

        return result;
    }

    /// <summary>返回指定 PID 的全部后代（含多层子进程），有界且防环。</summary>
    public static IReadOnlyList<int> Descendants(int rootPid, IReadOnlyDictionary<int, ProcessSnapshotItem> processes)
    {
        var children = new Dictionary<int, List<int>>();
        foreach (var item in processes.Values)
        {
            if (item.ParentProcessId <= 0 || item.ParentProcessId == item.ProcessId)
            {
                continue;
            }

            if (!children.TryGetValue(item.ParentProcessId, out var list))
            {
                list = [];
                children[item.ParentProcessId] = list;
            }

            list.Add(item.ProcessId);
        }

        var result = new List<int>();
        var visited = new HashSet<int> { rootPid };
        var queue = new Queue<int>();
        queue.Enqueue(rootPid);
        while (queue.Count > 0 && result.Count < 256)
        {
            var current = queue.Dequeue();
            if (!children.TryGetValue(current, out var direct))
            {
                continue;
            }

            foreach (var child in direct)
            {
                if (visited.Add(child))
                {
                    result.Add(child);
                    queue.Enqueue(child);
                }
            }
        }

        return result;
    }

    /// <summary>返回从 PID 到根的祖先链（不含自身），有界且防环。</summary>
    public static IReadOnlyList<int> Ancestors(int pid, IReadOnlyDictionary<int, ProcessSnapshotItem> processes)
    {
        var result = new List<int>();
        var visited = new HashSet<int> { pid };
        var current = pid;
        while (result.Count < 32 && processes.TryGetValue(current, out var item))
        {
            var parent = item.ParentProcessId;
            if (parent <= 0 || parent == current || !visited.Add(parent))
            {
                break;
            }

            result.Add(parent);
            current = parent;
        }

        return result;
    }

    private static bool IsAlive(int pid)
    {
        try
        {
            using var process = Process.GetProcessById(pid);
            return !process.HasExited;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return false;
        }
    }

    private static string? TrimOrNull(string? value) =>
        string.IsNullOrWhiteSpace(value) ? null : value.Trim();

    private static List<(int Pid, int ParentPid, string ExeName)> EnumerateToolhelp()
    {
        var result = new List<(int, int, string)>();
        var snapshot = CreateToolhelp32Snapshot(Th32csSnapProcess, 0);
        if (snapshot == IntPtr.Zero || snapshot == new IntPtr(-1))
        {
            return result;
        }

        try
        {
            var entry = new ProcessEntry32 { Size = (uint)Marshal.SizeOf<ProcessEntry32>() };
            if (!Process32FirstW(snapshot, ref entry))
            {
                return result;
            }

            do
            {
                result.Add(((int)entry.ProcessId, (int)entry.ParentProcessId, entry.ExeFile ?? string.Empty));
                entry.Size = (uint)Marshal.SizeOf<ProcessEntry32>();
            }
            while (Process32NextW(snapshot, ref entry) && result.Count < 4096);
        }
        finally
        {
            CloseHandle(snapshot);
        }

        return result;
    }

#pragma warning disable SYSLIB1054 // Toolhelp32 的 ByValTStr 结构用 DllImport 最简单；仅 Windows 调用。
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint processId);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool Process32FirstW(IntPtr snapshot, ref ProcessEntry32 entry);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool Process32NextW(IntPtr snapshot, ref ProcessEntry32 entry);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CloseHandle(IntPtr handle);
#pragma warning restore SYSLIB1054

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct ProcessEntry32
    {
        public uint Size;
        public uint Usage;
        public uint ProcessId;
        public IntPtr DefaultHeapId;
        public uint ModuleId;
        public uint Threads;
        public uint ParentProcessId;
        public int BasePriority;
        public uint Flags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)]
        public string? ExeFile;
    }
}
