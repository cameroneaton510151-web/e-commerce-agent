<#
    安装计划任务.ps1  -  register worker / beat as Windows Scheduled Tasks (auto-start + keep-alive)

    What it does
    ------------
    Creates (or overwrites) two scheduled tasks that run 服务化\celery_guard.ps1:

        AIPlatform-CeleryWorker   ->  guard -Role worker
        AIPlatform-CeleryBeat     ->  guard -Role beat

    The guard restarts celery whenever it exits, so the task only needs to run once per
    logon / boot. Settings used:

        AtLogOn trigger     (no admin needed)  -or-  AtStartup (needs admin, survives logoff)
        ExecutionTimeLimit  = 0   ->  unlimited; the default 3-day limit would kill a healthy worker
        Restart on failure  = 3 x 1 min (covers the guard itself being killed)
        Hidden window, no profile -> no flashing console

    Preconditions
    -------------
    Redis + MySQL should be up before celery starts. If they are not, the guard will keep
    retrying with backoff until they are - you will see it in logs\celery_*.guard.log.

    Usage
    -----
        powershell -ExecutionPolicy Bypass -File 服务化\安装计划任务.ps1                # per-logon, current user
        powershell -ExecutionPolicy Bypass -File 服务化\安装计划任务.ps1 -Trigger AtStartup   # needs admin
        powershell -ExecutionPolicy Bypass -File 服务化\安装计划任务.ps1 -RunNow

    Uninstall with 卸载计划任务.ps1.
#>

param(
    [ValidateSet('AtLogOn', 'AtStartup')]
    [string]$Trigger = 'AtLogOn',

    # Start both tasks immediately after registering
    [switch]$RunNow,

    # Only register the worker, or only beat
    [ValidateSet('both', 'worker', 'beat')]
    [string]$Only = 'both'
)

$ErrorActionPreference = 'Stop'

$Root  = Split-Path -Parent $PSScriptRoot
$Guard = Join-Path $PSScriptRoot 'celery_guard.ps1'

if (-not (Test-Path $Guard)) {
    Write-Host "[install] guard script missing: $Guard" -ForegroundColor Red
    exit 1
}

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if ($Trigger -eq 'AtStartup' -and -not $isAdmin) {
    Write-Host "[install] -Trigger AtStartup needs an elevated PowerShell (Run as administrator)." -ForegroundColor Red
    Write-Host "          Use the default -Trigger AtLogOn if you just want it to start when you log in."
    exit 1
}

function Install-One([string]$Role) {
    $name = if ($Role -eq 'worker') { 'AIPlatform-CeleryWorker' } else { 'AIPlatform-CeleryBeat' }

    $argLine = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -Role {1}' -f $Guard, $Role
    $action  = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argLine -WorkingDirectory $Root

    $taskTrigger = if ($Trigger -eq 'AtStartup') {
        New-ScheduledTaskTrigger -AtStartup
    } else {
        New-ScheduledTaskTrigger -AtLogOn
    }

    # ExecutionTimeLimit must be zero (unlimited). New-ScheduledTaskSettingsSet encodes
    # "unlimited" as [TimeSpan]::Zero; passing $null silently falls back to 3 days.
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew

    $principal = if ($Trigger -eq 'AtStartup') {
        New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    } else {
        New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
    }

    Register-ScheduledTask -TaskName $name -Action $action -Trigger $taskTrigger `
        -Settings $settings -Principal $principal `
        -Description "AI e-commerce platform - Celery $Role (kept alive by 服务化\celery_guard.ps1)" `
        -Force | Out-Null

    Write-Host "[install] registered: $name  (trigger=$Trigger)" -ForegroundColor Green

    if ($RunNow) {
        Start-ScheduledTask -TaskName $name
        Write-Host "[install] started: $name" -ForegroundColor Green
    }
}

if ($Only -in @('both', 'worker')) { Install-One 'worker' }
if ($Only -in @('both', 'beat'))   { Install-One 'beat' }

Write-Host ''
Write-Host "Verify:" -ForegroundColor Cyan
Write-Host "  Get-ScheduledTask -TaskName 'AIPlatform-Celery*' | Format-Table TaskName, State"
Write-Host "  Get-Content logs\celery_worker.guard.log -Tail 20"
Write-Host ''
Write-Host "Note: beat has Redis-side mutual exclusion (RedisScheduler lock), but two *workers*"
Write-Host "      would both consume the default queue. Do not start a manual worker while the"
Write-Host "      scheduled one is running."
