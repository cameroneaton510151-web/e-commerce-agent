<#
    查看状态.ps1  -  one-screen health view of the background pieces

    Shows: scheduled task state, celery processes, last guard log lines, worker ping.
#>

$Root = Split-Path -Parent $PSScriptRoot
$Py   = Join-Path $Root '00_运行环境\python虚拟环境\Scripts\python.exe'

Write-Host '=== Scheduled tasks ===' -ForegroundColor Cyan
Get-ScheduledTask -TaskName 'AIPlatform-Celery*' -ErrorAction SilentlyContinue |
    Format-Table TaskName, State, @{n='LastRun';e={$_.State}} -AutoSize

Write-Host '=== Processes ===' -ForegroundColor Cyan
$procs = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
         Where-Object { $_.CommandLine -and $_.CommandLine -match 'tasks\.celery_app' }
if ($procs) {
    $procs | ForEach-Object {
        $kind = if ($_.CommandLine -match 'beat') { 'beat' } else { 'worker' }
        Write-Host ("  {0,-6} pid={1}" -f $kind, $_.ProcessId)
    }
} else {
    Write-Host '  (none running)' -ForegroundColor Yellow
}

Write-Host '=== Worker ping (needs worker + Redis) ===' -ForegroundColor Cyan
Push-Location (Join-Path $Root '01_项目源码')
try {
    & $Py -m celery -A tasks.celery_app inspect ping 2>&1 | Select-Object -First 4
} finally {
    Pop-Location
}

Write-Host '=== Last guard log lines ===' -ForegroundColor Cyan
foreach ($role in 'worker', 'beat') {
    $f = Join-Path $Root "logs\celery_$role.guard.log"
    if (Test-Path $f) {
        Write-Host ("-- $role --")
        Get-Content $f -Tail 5 -Encoding UTF8
    }
}
