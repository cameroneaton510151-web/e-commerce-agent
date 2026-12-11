<#
    卸载计划任务.ps1  -  remove the scheduled tasks and stop the celery processes they started

    Usage
    -----
        powershell -ExecutionPolicy Bypass -File 服务化\卸载计划任务.ps1
        powershell -ExecutionPolicy Bypass -File 服务化\卸载计划任务.ps1 -KeepRunning   # only unregister

    This kills python.exe processes whose command line contains tasks.celery_app
    (i.e. worker / beat started for this project). Any other python process is untouched.
#>

param(
    [switch]$KeepRunning
)

$ErrorActionPreference = 'Continue'

$names = @('AIPlatform-CeleryWorker', 'AIPlatform-CeleryBeat')

foreach ($n in $names) {
    $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    if ($null -eq $t) {
        Write-Host "[uninstall] not found: $n"
        continue
    }
    if (-not $KeepRunning) {
        Stop-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    }
    Unregister-ScheduledTask -TaskName $n -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "[uninstall] removed: $n" -ForegroundColor Green
}

if (-not $KeepRunning) {
    $procs = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
             Where-Object { $_.CommandLine -and $_.CommandLine -match 'tasks\.celery_app' }
    if ($procs) {
        foreach ($p in $procs) {
            Write-Host ("[uninstall] stopping pid={0} : {1}" -f $p.ProcessId, $p.CommandLine)
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
    } else {
        Write-Host '[uninstall] no celery process found'
    }

    # guards live in powershell.exe, they would restart celery after we killed it
    $guards = Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" |
              Where-Object { $_.CommandLine -and $_.CommandLine -match 'celery_guard\.ps1' }
    foreach ($g in $guards) {
        Write-Host ("[uninstall] stopping guard pid={0}" -f $g.ProcessId)
        Stop-Process -Id $g.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

Write-Host '[uninstall] done. Logs are kept in logs\ for post-mortem.' -ForegroundColor Green
