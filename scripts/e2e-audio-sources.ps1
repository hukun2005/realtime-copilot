#Requires -Version 7.0
<#
.SYNOPSIS
  Windows 真实音频来源端到端验证（Level 3）：真实 Core + 真实 C# sidecar + 真实 WASAPI。

.DESCRIPTION
  验证音频设备/应用自动发现、策略切换（进程级 → 系统回环）、目标进程退出后的自动回退、
  sidecar 去重与资源释放。使用独立临时数据目录和随机端口，不影响已运行的 Copilot 实例。
  不包含真实腾讯会议会议语音（Level 4）；需要登录会议时请由人工验收。

.EXAMPLE
  pwsh -NoProfile -File scripts/e2e-audio-sources.ps1
  pwsh -NoProfile -File scripts/e2e-audio-sources.ps1 -TestWeMeetDiscovery
#>
param(
    [string]$Configuration = "Release",
    [int]$ToneSeconds = 45,
    [switch]$TestWeMeetDiscovery
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$dataDir = Join-Path ([System.IO.Path]::GetTempPath()) ("rtc-audio-sources-" + [guid]::NewGuid().ToString("N"))
$core = $null
$player = $null
$ambient = $null
$weMeet = $null
$weMeetLaunched = $false
$weMeetLaunchTime = $null

function Stop-LaunchedWeMeet {
    if (-not $weMeetLaunched -or -not $weMeetLaunchTime) { return }
    $started = @("WeMeetApp", "WMExternal", "XnnExternal", "WeMeetCrashHandler")
    Get-Process -Name $started -ErrorAction SilentlyContinue |
        Where-Object { $_.StartTime -ge $weMeetLaunchTime.AddSeconds(-2) } |
        ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
    $script:weMeetLaunched = $false
}

function Get-VenvPython {
    foreach ($candidate in @((Join-Path $root ".venv/Scripts/python.exe"), (Join-Path $root ".venv/bin/python"))) {
        if (Test-Path $candidate) { return $candidate }
    }
    throw "no .venv python found; run 'uv sync' first"
}

function Wait-ForRuntime([string]$path, [int]$timeoutSeconds = 30) {
    $deadline = (Get-Date).AddSeconds($timeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Path $path) {
            try { return Get-Content $path -Raw | ConvertFrom-Json } catch { Start-Sleep -Milliseconds 200; continue }
        }
        Start-Sleep -Milliseconds 200
    }
    throw "core did not write $path within $timeoutSeconds seconds"
}

function Wait-Until([scriptblock]$Condition, [string]$Description, [int]$TimeoutSeconds = 15) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $last = $null
    while ((Get-Date) -lt $deadline) {
        try {
            $last = & $Condition
            if ($last) { return $last }
        } catch {
            $last = $_.Exception.Message
        }
        Start-Sleep -Milliseconds 250
    }
    throw "timeout waiting for $Description; last=$($last | ConvertTo-Json -Depth 6 -Compress)"
}

try {
    if (-not $IsWindows) { throw "e2e-audio-sources.ps1 仅支持 Windows" }
    New-Item -ItemType Directory -Path $dataDir | Out-Null
    $runtimePath = Join-Path $dataDir "runtime.json"
    $python = Get-VenvPython
    $playerDll = Join-Path $root "tools/tone-player/bin/$Configuration/net10.0/tone-player.dll"
    $captureDll = Join-Path $root "services/audio-capture/bin/$Configuration/net10.0/audio-capture.dll"

    & dotnet build (Join-Path $root "services/audio-capture/AudioCapture.csproj") -c $Configuration --nologo | Out-Null
    & dotnet build (Join-Path $root "tools/tone-player/TonePlayer.csproj") -c $Configuration --nologo | Out-Null

    $env:RTC_DATA_DIR = $dataDir
    $env:RTC_SERVER_PORT = "0"
    $env:RTC_CAPTURE_SIDECAR = "dotnet $captureDll"
    Remove-Item Env:RTC_CAPTURE_SIMULATED -ErrorAction SilentlyContinue
    $core = Start-Process -FilePath $python -ArgumentList "-m", "copilot_core" `
        -WorkingDirectory $root -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $dataDir "core.out") `
        -RedirectStandardError (Join-Path $dataDir "core.err")
    $runtime = Wait-ForRuntime $runtimePath
    $corePid = if ($runtime.pid -and [int]$runtime.pid -gt 0) { [int]$runtime.pid } else { $core.Id }
    $base = "http://127.0.0.1:$($runtime.port)"
    $token = [string]$runtime.token
    $headers = @{ "X-Copilot-Token" = $token }
    Write-Host "[audio-e2e] core ready on $($runtime.port)"

    function Invoke-Api([string]$Method, [string]$Path, $Body = $null) {
        $params = @{ Uri = "$base$Path"; Method = $Method; Headers = $headers; TimeoutSec = 30 }
        if ($null -ne $Body) {
            $params.ContentType = "application/json"
            $params.Body = ($Body | ConvertTo-Json -Depth 8)
        }
        Invoke-RestMethod @params
    }

    function Get-Status { Invoke-Api "GET" "/api/audio/status" }
    function Get-Health { Invoke-RestMethod -Uri "$base/healthz" -TimeoutSec 5 }

    # 1) 设备/应用自动发现（真实 sidecar --scan-audio）。
    $sources = Invoke-Api "GET" "/api/audio/sources"
    if (-not $sources.supported) { throw "audio discovery unsupported: $($sources.discovery | ConvertTo-Json -Compress)" }
    if (-not $sources.processLoopback.supported) { throw "process loopback should be supported on this Windows build" }
    if ($sources.devices.Count -lt 1) { throw "no audio devices discovered" }
    if (-not ($sources.devices | Where-Object { $_.direction -eq "playback" -and $_.isDefault })) { throw "no default playback device discovered" }
    $scanMeta = $sources.discovery | ConvertTo-Json -Compress
    Write-Host "[audio-e2e] discovered devices=$($sources.devices.Count) apps=$($sources.applications.Count) build=$($sources.windowsBuild) processLoopback=$($sources.processLoopback.supported) meta=$scanMeta"

    $forced = Invoke-Api "POST" "/api/audio/scan"
    if ($forced.discovery.cached) { throw "POST /api/audio/scan must force a fresh scan" }

    # 2) 真实播放进程 + 手动应用（进程级采集）。
    $player = Start-Process -FilePath "dotnet" -ArgumentList $playerDll, "$ToneSeconds" -PassThru -WindowStyle Hidden
    Start-Sleep -Milliseconds 1200
    $app = Wait-Until {
        $scanned = Invoke-Api "GET" "/api/audio/sources?refresh=true"
        $match = $scanned.applications | Where-Object { $_.processId -eq $player.Id -or $_.isRunning -and $_.sessionState -eq "active" -and $_.processName -match "dotnet|tone-player" } | Select-Object -First 1
        if ($match) { return @{ scan = $scanned; app = $match } }
        return $null
    } "tone-player audio session discovery" 15
    $appInfo = $app.app
    Write-Host "[audio-e2e] tone app sourceId=$($appInfo.sourceId) processId=$($appInfo.processId) processName=$($appInfo.processName) sessionState=$($appInfo.sessionState)"
    if ($appInfo.processId -ne $player.Id) { throw "discovered app pid $($appInfo.processId) != tone player pid $($player.Id)" }

    $switched = Invoke-Api "POST" "/api/audio/switch" @{
        policy = "manual_app"
        sourceId = $appInfo.sourceId
        processId = $player.Id
        allowFallback = $true
        mic = @{ enabled = $false }
    }
    if ($switched.selection.policy -ne "manual_app") { throw "policy not saved" }
    $processState = Wait-Until {
        $s = Get-Status
        if ($s.capture.state -eq "error") { throw "process capture failed: $($s.capture.errorCode) $($s.capture.error)" }
        if ($s.capture.state -eq "capturing" -and $s.capture.mode -eq "process" -and $s.capture.dataReceived -and $s.capture.framesReceived -ge 20 -and $s.audio.lastPeakDbfs -gt -60) {
            return $s
        }
        return $null
    } "process loopback capturing with audible frames" 20
    $health = Get-Health
    $processSidecarPid = [int]$health.capture.sidecarPid
    $processGeneration = [int]$health.capture.generation
    Write-Host "[audio-e2e] process capture capturing: frames=$($processState.capture.framesReceived) peak=$([math]::Round($processState.audio.lastPeakDbfs, 2))dB source=$($processState.capture.captureSource.sourceType) pid=$($processState.capture.captureSource.processId) sidecar=$processSidecarPid gen=$processGeneration"
    if ($processState.capture.captureSource.sourceType -ne "process_loopback") { throw "captureSource is not process_loopback" }
    if ($processState.capture.captureSource.processId -ne $player.Id) { throw "captureSource processId mismatch" }

    # 3) 目标进程退出 → 自动回退到系统回环，保留故障记录。
    # 先启动另一个无关播放进程，确保系统回环有真实可听音频，Fallback 后能验证收到有效帧。
    $ambient = Start-Process -FilePath "dotnet" -ArgumentList $playerDll, "20" -PassThru -WindowStyle Hidden
    Start-Sleep -Milliseconds 900
    Stop-Process -Id $player.Id -Force
    $fallbackState = Wait-Until {
        $s = Get-Status
        if ($s.capture.state -eq "capturing" -and $s.capture.mode -eq "loopback" -and $s.capture.fallback -and $s.capture.fallback.used -and $s.capture.dataReceived -and $s.fallbackHistory.Count -ge 1) {
            return $s
        }
        return $null
    } "fallback to system loopback after target process exit" 20
    $fallback = $fallbackState.capture.fallback
    Write-Host "[audio-e2e] fallback used=$($fallback.used) $($fallback.fromMode)->$($fallback.toMode) code=$($fallback.code) reason=$($fallback.reason) source=$($fallbackState.capture.captureSource.sourceType)"
    if ($fallback.fromMode -ne "process" -or $fallback.toMode -ne "loopback") { throw "unexpected fallback modes" }
    if ($fallbackState.capture.captureSource.sourceType -ne "system_loopback") { throw "fallback captureSource is not system_loopback" }
    $afterFallback = Wait-Until {
        $s = Get-Status
        if ($s.capture.framesReceived -gt ($fallbackState.capture.framesReceived + 10) -and $s.audio.lastPeakDbfs -gt -60) { return $s }
        return $null
    } "audible frames from system loopback after fallback" 10
    Write-Host "[audio-e2e] fallback audible frames=$($afterFallback.capture.framesReceived) peak=$([math]::Round($afterFallback.audio.lastPeakDbfs, 2))dB"

    # 4) 显式切换回仅系统回环：旧 sidecar 退出，新 sidecar 单独运行（ambient 仍在播放，保证能验证帧到达）。
    $loopbackSwitch = Invoke-Api "POST" "/api/audio/switch" @{
        policy = "loopback_only"
        allowFallback = $false
        mic = @{ enabled = $false }
    }
    if ($loopbackSwitch.selection.policy -ne "loopback_only") { throw "loopback_only policy not saved" }
    $loopbackState = Wait-Until {
        $s = Get-Status
        if ($s.capture.state -eq "capturing" -and $s.capture.mode -eq "loopback" -and $s.capture.dataReceived -and $s.capture.framesReceived -ge 10 -and -not $s.capture.fallback) {
            return $s
        }
        return $null
    } "system loopback capture after explicit switch" 20
    $loopbackHealth = Get-Health
    $loopbackSidecarPid = [int]$loopbackHealth.capture.sidecarPid
    if ($loopbackSidecarPid -eq $processSidecarPid) { throw "sidecar was not replaced on switch" }
    if ($loopbackHealth.capture.generation -le $processGeneration) { throw "generation did not advance on switch" }
    if (Get-Process -Id $processSidecarPid -ErrorAction SilentlyContinue) { throw "old sidecar $processSidecarPid still running after switch" }
    Write-Host "[audio-e2e] explicit switch loopback capturing: frames=$($loopbackState.capture.framesReceived) source=$($loopbackState.capture.captureSource.sourceType) sidecar=$loopbackSidecarPid gen=$($loopbackHealth.capture.generation)"
    if ($ambient -and -not $ambient.HasExited) { Stop-Process -Id $ambient.Id -Force -ErrorAction SilentlyContinue }
    $ambient = $null

    # 5) 停止采集：状态回到 idle，sidecar 进程退出。
    $stopOut = & $python (Join-Path $root "scripts/control_client.py") stop --runtime $runtimePath 2>&1 | Select-Object -Last 1
    $stop = $stopOut | ConvertFrom-Json
    if (-not $stop.ok) { throw "stop failed: $stopOut" }
    Start-Sleep -Milliseconds 400
    if (Get-Process -Id $loopbackSidecarPid -ErrorAction SilentlyContinue) { throw "sidecar $loopbackSidecarPid still running after stop" }
    $idleHealth = Get-Health
    if ($idleHealth.capture.state -ne "idle") { throw "capture state is $($idleHealth.capture.state) after stop" }
    Write-Host "[audio-e2e] stop ok: state=idle sidecar released"

    # 6) 可选：真实腾讯会议桌面客户端发现（仅进程/会话发现，不是 Level 4 会议语音采集）。
    $weMeetResult = $null
    if ($TestWeMeetDiscovery) {
        $exe = "C:\Program Files\Tencent\WeMeet\WeMeetApp.exe"
        if (-not (Test-Path $exe)) { throw "WeMeet not installed at $exe" }
        $existing = Get-Process -Name "WeMeetApp" -ErrorAction SilentlyContinue
        if ($existing) {
            $weMeetResult = (Invoke-Api "POST" "/api/audio/scan").tencentMeeting
            Write-Host "[audio-e2e] WeMeet already running; discovery state=$($weMeetResult.state) appFound=$($weMeetResult.appFound)"
        } else {
            $weMeetLaunchTime = Get-Date
            $weMeetLaunched = $true
            $weMeet = Start-Process -FilePath $exe -PassThru
            $weMeetResult = Wait-Until {
                $snap = Invoke-Api "POST" "/api/audio/scan"
                if ($snap.tencentMeeting.appFound) { return $snap.tencentMeeting }
                return $null
            } "WeMeet process discovery" 20
            Write-Host "[audio-e2e] WeMeet discovery state=$($weMeetResult.state) appFound=$($weMeetResult.appFound) processCount=$($weMeetResult.processes.Count) rootPid=$($weMeetResult.rootProcessId) sessionFound=$($weMeetResult.sessionFound)"
            if ($weMeetResult.processes.Count -lt 1) { throw "WeMeet detected but no process details" }
            & taskkill /PID $weMeet.Id /T /F 2>$null | Out-Null
            Start-Sleep -Milliseconds 500
            Stop-LaunchedWeMeet
        }
    }

    [pscustomobject]@{
        ok = $true
        windowsBuild = $sources.windowsBuild
        devices = $sources.devices.Count
        applications = $sources.applications.Count
        processLoopback = $sources.processLoopback.supported
        processCaptureFrames = $processState.capture.framesReceived
        processCapturePeakDbfs = [math]::Round($processState.audio.lastPeakDbfs, 2)
        fallbackCode = $fallback.code
        fallbackReason = $fallback.reason
        loopbackFrames = $loopbackState.capture.framesReceived
        sidecarsReleased = $true
        weMeetState = if ($weMeetResult) { $weMeetResult.state } else { $null }
    } | ConvertTo-Json -Depth 4
    Write-Host "[audio-e2e] PASS"
}
finally {
    if ($player -and -not $player.HasExited) { Stop-Process -Id $player.Id -Force -ErrorAction SilentlyContinue }
    if ($ambient -and -not $ambient.HasExited) { Stop-Process -Id $ambient.Id -Force -ErrorAction SilentlyContinue }
    if ($weMeet -and -not $weMeet.HasExited) { & taskkill /PID $weMeet.Id /T /F 2>$null | Out-Null }
    Stop-LaunchedWeMeet
    if ($corePid -and $corePid -ne $core.Id) { Stop-Process -Id $corePid -Force -ErrorAction SilentlyContinue }
    if ($core -and -not $core.HasExited) { Stop-Process -Id $core.Id -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 500
    Remove-Item -Recurse -Force $dataDir -ErrorAction SilentlyContinue
}
