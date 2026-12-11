<#
    celery_guard.ps1  -  keep Celery worker / beat alive on Windows (no third-party service manager)

    Why this exists
    ---------------
    `celery -A tasks.celery_app worker --pool=solo` run by hand dies with the console window,
    and nothing restarts it. On Windows there is no systemd, and registering a real Windows
    service needs a wrapper (NSSM / WinSW) that has to be downloaded - not available offline.
    This script is the zero-dependency middle ground:

        process exits  ->  wait (exponential backoff)  ->  start again  ->  forever

    It is meant to be launched by Task Scheduler (see 安装计划任务.ps1) or by the user's own
    startup folder. It does NOT install anything and does NOT touch the registry by itself.

    Usage
    -----
        powershell -ExecutionPolicy Bypass -File 服务化\celery_guard.ps1 -Role worker
        powershell -ExecutionPolicy Bypass -File 服务化\celery_guard.ps1 -Role beat

    Logs
    ----
        logs\celery_worker.log        celery's own stdout/stderr (appended)
        logs\celery_worker.guard.log  start / stop / exit-code / backoff records
#>

param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('worker', 'beat')]
    [string]$Role,

    # Stop the guard itself instead of restarting after this many consecutive crashes
    # (0 = never give up, keep backing off up to MaxDelaySeconds)
    [int]$MaxCrashes = 0,

    # Backoff ceiling in seconds
    [int]$MaxDelaySeconds = 60,

    # Allow a second instance of the same role. Off by default: two workers on the same
    # queue would both consume tasks, two beats would fire the scan twice as often.
    [switch]$AllowDuplicate
)

$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$Py   = Join-Path $Root '00_运行环境\python虚拟环境\Scripts\python.exe'
$Src  = Join-Path $Root '01_项目源码'
$Logs = Join-Path $Root 'logs'

if (-not (Test-Path $Py)) {
    Write-Host "[guard] python not found: $Py" -ForegroundColor Red
    exit 1
}
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

$appLog   = Join-Path $Logs "celery_$Role.log"
$guardLog = Join-Path $Logs "celery_$Role.guard.log"
$pidFile  = Join-Path $Logs "celery_$Role.pid"

function Write-Guard([string]$msg) {
    $line = "[{0}] [guard:{1}] {2}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Role, $msg
    Add-Content -Path $guardLog -Value $line -Encoding UTF8
    Write-Host $line
}

# Path env: make sure scripts\ and the venv are reachable, same as 启动异步任务.bat does
$env:PATH = (Split-Path -Parent $Py) + ';' + $env:PATH
Set-Location $Src

$celeryArgs = if ($Role -eq 'worker') {
    @('-m', 'celery', '-A', 'tasks.celery_app', 'worker', '--pool=solo', '--loglevel=info')
} else {
    @('-m', 'celery', '-A', 'tasks.celery_app', 'beat', '--loglevel=info')
}

Set-Content -Path $pidFile -Value $PID -Encoding ASCII
Write-Guard ("started, pid={0}, args: {1} {2}" -f $PID, $Py, ($celeryArgs -join ' '))

# Refuse to run next to an already-running instance of the same role.
# Handy when someone left 启动异步任务.bat open and then registers the scheduled task.
if (-not $AllowDuplicate) {
    $siblings = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
                Where-Object {
                    $_.CommandLine -and
                    $_.CommandLine -match 'tasks\.celery_app' -and
                    (($Role -eq 'beat') -eq [bool]($_.CommandLine -match 'beat'))
                }
    if ($siblings) {
        $ids = ($siblings | ForEach-Object { $_.ProcessId }) -join ', '
        Write-Guard ("refusing to start: a $Role is already running (pid=$ids). Use -AllowDuplicate to override.")
        exit 2
    }
}

$crashes = 0
while ($true) {
    $started = Get-Date
    Write-Guard 'launching celery...'

    # *>> appends both stdout and stderr; the call blocks until the process exits,
    # which is exactly what a guard needs.
    & $Py @celeryArgs *>> $appLog
    $code = $LASTEXITCODE
    $ranFor = [int]((Get-Date) - $started).TotalSeconds

    if ($ranFor -ge 120) {
        # It survived two minutes: treat as a normal exit, reset the backoff
        $crashes = 0
    } else {
        $crashes++
    }

    Write-Guard ("celery exited, code={0}, ran={1}s, consecutive quick crashes={2}" -f $code, $ranFor, $crashes)

    if ($MaxCrashes -gt 0 -and $crashes -ge $MaxCrashes) {
        Write-Guard "hit MaxCrashes=$MaxCrashes, guard exits (inspect $appLog)"
        exit 1
    }

    # 3, 6, 12, 24, 48, 60(cap) seconds
    $delay = [Math]::Min($MaxDelaySeconds, [Math]::Pow(2, [Math]::Min($crashes, 5)) * 3)
    $delay = [int]$delay
    Write-Guard ("restarting in {0}s (Ctrl+C to stop the guard)" -f $delay)
    Start-Sleep -Seconds $delay
}
