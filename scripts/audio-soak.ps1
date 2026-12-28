#Requires -Version 7.0
<#
.SYNOPSIS
  音频采集长稳测试（Level 3 真实 Windows/真实 WASAPI）：持续采集并统计帧、丢帧、内存与 CPU。

.DESCRIPTION
  使用独立临时数据目录和随机端口启动真实 Core + 真实 C# sidecar。
  通过 tone-player 播放静音（gain=0）维持真实 WASAPI 流，避免长稳测试时持续出声。
  支持 loopback（系统回环）与 process（进程级 loopback，目标为 tone-player 进程）两种模式。
  输出一个有界的 JSON 摘要（不记录音频内容或密钥）。

.EXAMPLE
  pwsh -NoProfile -File scripts/audio-soak.ps1 -Minutes 30 -OutputPath docs/reports/audio-soak-30m-loopback.json
#>
param(
    [double]$Minutes = 30,
    [ValidateSet("loopback", "process")]
    [string]$Mode = "loopback",
    [int]$SampleSeconds = 30,
    [string]$Configuration = "Release",
    [string]$OutputPath = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$dataDir = Join-Path ([System.IO.Path]::GetTempPath()) ("rtc-audio-soak-" + [guid]::NewGuid().ToString("N"))
$core = $null
$player = $null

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

function Get-MemoryMb([int]$ProcessId) {
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $p) { return $null }
    return [math]::Round($p.WorkingSet64 / 1MB, 2)
}

function Get-CpuSeconds([int]$ProcessId) {
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $p) { return $null }
    return [math]::Round($p.TotalProcessorTime.TotalSeconds, 2)
}

try {
    if (-not $IsWindows) { throw "audio-soak.ps1 仅支持 Windows" }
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
    $headers = @{ "X-Copilot-Token" = [string]$runtime.token }

    function Invoke-Api([string]$Method, [string]$Path, $Body = $null) {
        $params = @{ Uri = "$base$Path"; Method = $Method; Headers = $headers; TimeoutSec = 30 }
        if ($null -ne $Body) {
            $params.ContentType = "application/json"
            $params.Body = ($Body | ConvertTo-Json -Depth 8)
        }
        Invoke-RestMethod @params
    }

    $playerSeconds = [math]::Ceiling($Minutes * 60) + 120
    $player = Start-Process -FilePath "dotnet" -ArgumentList $playerDll, "$playerSeconds", "0" -PassThru -WindowStyle Hidden
    Start-Sleep -Milliseconds 1200

    if ($Mode -eq "process") {
        $scan = Invoke-Api "POST" "/api/audio/scan"
        $app = $scan.applications | Where-Object { $_.processId -eq $player.Id } | Select-Object -First 1
        if (-not $app) { throw "tone-player audio session not discovered for pid $($player.Id)" }
        Invoke-Api "POST" "/api/audio/switch" @{
            policy = "manual_app"; sourceId = $app.sourceId; processId = $player.Id; allowFallback = $false
            mic = @{ enabled = $false }
        } | Out-Null
    } else {
        Invoke-Api "POST" "/api/audio/switch" @{
            policy = "loopback_only"; allowFallback = $false; mic = @{ enabled = $false }
        } | Out-Null
    }

    $startDeadline = (Get-Date).AddSeconds(20)
    $capture = $null
    while ((Get-Date) -lt $startDeadline) {
        $status = Invoke-Api "GET" "/api/audio/status"
        if ($status.capture.state -eq "error") { throw "capture failed: $($status.capture.errorCode) $($status.capture.error)" }
        if ($status.capture.state -eq "capturing" -and $status.capture.dataReceived -and $status.capture.framesReceived -ge 10) {
            $capture = $status.capture
            break
        }
        Start-Sleep -Milliseconds 250
    }
    if (-not $capture) { throw "capture did not start receiving frames in time" }

    $health = Invoke-RestMethod -Uri "$base/healthz" -TimeoutSec 5
    $sidecarPid = [int]$health.capture.sidecarPid
    if ($sidecarPid -le 0) { throw "sidecar pid unavailable" }
    $started = Get-Date
    $deadline = $started.AddMinutes($Minutes)
    $samples = [System.Collections.Generic.List[object]]::new()
    $coreMem = [System.Collections.Generic.List[double]]::new()
    $sidecarMem = [System.Collections.Generic.List[double]]::new()
    $coreCpuStart = Get-CpuSeconds $corePid
    $sidecarCpuStart = Get-CpuSeconds $sidecarPid
    $prevFrames = [int64]$capture.framesReceived
    $interruptions = 0
    $generation = [int]$capture.generation
    $peaks = [System.Collections.Generic.List[double]]::new()
    $errors = 0

    while ((Get-Date) -lt $deadline) {
        $sleepSeconds = [math]::Min([double]$SampleSeconds, [math]::Max(0.2, ($deadline - (Get-Date)).TotalSeconds))
        Start-Sleep -Seconds $sleepSeconds
        try {
            $status = Invoke-Api "GET" "/api/audio/status"
        } catch {
            $errors++
            continue
        }
        $cap = $status.capture
        $audio = $status.audio
        if ($cap.state -ne "capturing") { throw "capture left capturing state: $($cap.state) $($cap.errorCode) $($cap.error)" }
        if ([int]$cap.generation -ne $generation) { throw "capture generation changed during soak: $generation -> $($cap.generation)" }
        $frames = [int64]($cap.framesReceived)
        if ($frames -le $prevFrames) { $interruptions++ }
        $prevFrames = $frames
        $peak = if ($null -ne $audio.lastPeakDbfs) { [double]$audio.lastPeakDbfs } else { -120.0 }
        $peaks.Add($peak)
        $cm = Get-MemoryMb $corePid
        $sm = Get-MemoryMb $sidecarPid
        if ($null -ne $cm) { $coreMem.Add([double]$cm) }
        if ($null -ne $sm) { $sidecarMem.Add([double]$sm) }
        $samples.Add([pscustomobject]@{
            atMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
            framesReceived = $frames
            totalFrames = $audio.frames
            gaps = $audio.gaps
            duplicates = $audio.duplicates
            invalid = $audio.invalid
            dropped = $audio.dropped
            lastPeakDbfs = [math]::Round($peak, 2)
            coreMb = $cm
            sidecarMb = $sm
        })
    }

    $final = Invoke-Api "GET" "/api/audio/status"
    $coreCpuEnd = Get-CpuSeconds $corePid
    $sidecarCpuEnd = Get-CpuSeconds $sidecarPid
    $stopOut = & $python (Join-Path $root "scripts/control_client.py") stop --runtime $runtimePath 2>&1 | Select-Object -Last 1
    $stop = $stopOut | ConvertFrom-Json
    if (-not $stop.ok) { throw "stop failed: $stopOut" }
    Start-Sleep -Milliseconds 400
    if (Get-Process -Id $sidecarPid -ErrorAction SilentlyContinue) { throw "sidecar $sidecarPid still running after stop" }
    $idleHealth = Invoke-RestMethod -Uri "$base/healthz" -TimeoutSec 5
    if ($idleHealth.capture.state -ne "idle") { throw "capture not idle after soak stop" }

    $elapsed = ((Get-Date) - $started).TotalSeconds
    $audio = $final.audio
    $summary = [ordered]@{
        ok = $true
        mode = $Mode
        simulated = $false
        requestedMinutes = $Minutes
        elapsedSeconds = [math]::Round($elapsed, 1)
        sampleSeconds = $SampleSeconds
        sampleCount = $samples.Count
        capture = [ordered]@{
            state = $final.capture.state
            sourceType = $final.capture.captureSource.sourceType
            processId = $final.capture.captureSource.processId
            generation = $final.capture.generation
            framesReceived = $final.capture.framesReceived
            totalFrames = $audio.frames
            gaps = $audio.gaps
            duplicates = $audio.duplicates
            invalid = $audio.invalid
            tooLarge = $audio.tooLarge
            rateLimited = $audio.rateLimited
            timestampRegressions = $audio.timestampRegressions
            dropped = $audio.dropped
            interruptions = $interruptions
            failedSampleRequests = $errors
            meanLastPeakDbfs = if ($peaks.Count -gt 0) { [math]::Round(($peaks | Measure-Object -Average).Average, 2) } else { $null }
            fallbackUsed = [bool]$final.capture.fallback
        }
        resources = [ordered]@{
            coreMemoryStartMb = if ($coreMem.Count -gt 0) { $coreMem[0] } else { $null }
            coreMemoryEndMb = Get-MemoryMb $corePid
            coreMemoryPeakMb = if ($coreMem.Count -gt 0) { ($coreMem | Measure-Object -Maximum).Maximum } else { $null }
            sidecarMemoryStartMb = if ($sidecarMem.Count -gt 0) { $sidecarMem[0] } else { $null }
            sidecarMemoryEndMb = $sidecarMem[$sidecarMem.Count - 1]
            sidecarMemoryPeakMb = if ($sidecarMem.Count -gt 0) { ($sidecarMem | Measure-Object -Maximum).Maximum } else { $null }
            coreCpuSeconds = if ($null -ne $coreCpuEnd -and $null -ne $coreCpuStart) { [math]::Round($coreCpuEnd - $coreCpuStart, 2) } else { $null }
            sidecarCpuSeconds = if ($null -ne $sidecarCpuEnd -and $null -ne $sidecarCpuStart) { [math]::Round($sidecarCpuEnd - $sidecarCpuStart, 2) } else { $null }
        }
        cleanup = [ordered]@{
            captureIdleAfterStop = ($idleHealth.capture.state -eq "idle")
            sidecarExitedAfterStop = -not [bool](Get-Process -Id $sidecarPid -ErrorAction SilentlyContinue)
        }
    }
    $summaryJson = $summary | ConvertTo-Json -Depth 5
    if ($OutputPath) {
        $resolved = if ([System.IO.Path]::IsPathRooted($OutputPath)) { $OutputPath } else { Join-Path $root $OutputPath }
        $parent = Split-Path -Parent $resolved
        if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
        Set-Content -Path $resolved -Value $summaryJson -Encoding UTF8
        Write-Host "[audio-soak] report written to $resolved"
    }
    Write-Host $summaryJson
    Write-Host "[audio-soak] PASS mode=$Mode elapsed=$([math]::Round($elapsed,1))s frames=$($audio.frames) gaps=$($audio.gaps) invalid=$($audio.invalid)"
}
finally {
    if ($player -and -not $player.HasExited) { Stop-Process -Id $player.Id -Force -ErrorAction SilentlyContinue }
    if ($corePid -and $corePid -ne $core.Id) { Stop-Process -Id $corePid -Force -ErrorAction SilentlyContinue }
    if ($core -and -not $core.HasExited) { Stop-Process -Id $core.Id -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 500
    Remove-Item -Recurse -Force $dataDir -ErrorAction SilentlyContinue
}
