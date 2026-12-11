<#
.SYNOPSIS
    电商项目一键回归：环境自检 → 全量用例 → 结果汇总。

.DESCRIPTION
    把 02_测试与压测 下所有 pytest 用例串成一条命令，输出机器可读的
    JUnit XML 与可读日志，并用退出码表达结果（供本地双击、git hook、
    CI 复用同一份逻辑）：

        0 = 全部通过（允许 skip）
        1 = 有失败或错误
        2 = 环境不满足（找不到 Python / pytest 未安装）

    设计取舍：
    - 测试统一走 SQLite 临时库，不依赖 MySQL，所以这里只预检 Redis；
    - Redis 不可用不直接判失败：真机链路与并发压测会自动 skip，
      其余用例照常给出结论，并在结尾明确提示被跳过的原因；
    - 报告写在 02_测试与压测\\_reports（已 gitignore），不污染代码树。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File 02_测试与压测\\run_regression.ps1

.EXAMPLE
    # 只跑超时取消相关用例
    ...\\run_regression.ps1 -Keyword timeout
#>
[CmdletBinding()]
param(
    # 只跑用例名匹配该关键字的部分（透传给 pytest -k）
    [string]$Keyword = '',
    # 跳过 Redis 预检（已知无 Redis 时省掉等待）
    [switch]$SkipEnvCheck,
    # 跑完自动打开报告目录
    [switch]$OpenReport
)

$ErrorActionPreference = 'Stop'

$TestDir = $PSScriptRoot
$Root = Split-Path -Parent $TestDir
$ReportDir = Join-Path $TestDir '_reports'
$Stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$JunitPath = Join-Path $ReportDir 'junit.xml'
$LogPath = Join-Path $ReportDir "regression_$Stamp.log"
New-Item -ItemType Directory -Force -Path $ReportDir | Out-Null
Remove-Item $JunitPath -ErrorAction SilentlyContinue

Write-Host ''
Write-Host '============================================================' -ForegroundColor Cyan
Write-Host '   电商项目 - 回归测试' -ForegroundColor Cyan
Write-Host "   根目录 : $Root" -ForegroundColor Gray
Write-Host "   时间   : $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" -ForegroundColor Gray
Write-Host '============================================================' -ForegroundColor Cyan

# ---------------------------------------------------------------- 1. 解释器
$Python = Join-Path $Root '00_运行环境\python虚拟环境\Scripts\python.exe'
if (-not (Test-Path $Python)) {
    $fallback = Get-Command python -ErrorAction SilentlyContinue
    if (-not $fallback) {
        Write-Host '[FAIL] 找不到 Python 解释器，也没有项目虚拟环境' -ForegroundColor Red
        exit 2
    }
    $Python = $fallback.Source
    Write-Host "[WARN] 项目虚拟环境缺失，回退系统 Python：$Python" -ForegroundColor Yellow
}

$version = & $Python -c "import sys; print(sys.version.split()[0])" 2>&1
Write-Host "[ OK ] Python $version  ->  $Python" -ForegroundColor Green

& $Python -c "import pytest" 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host '[FAIL] 当前 Python 没有 pytest，请先安装依赖：' -ForegroundColor Red
    Write-Host "       $Python -m pip install -r `"$(Join-Path $Root '01_项目源码\requirements.txt')`"" -ForegroundColor Yellow
    exit 2
}

# ---------------------------------------------------------------- 2. Redis
$RedisReady = $false
if (-not $SkipEnvCheck) {
    $RedisUrl = if ($env:REDIS_URL) { $env:REDIS_URL } else { 'redis://127.0.0.1:6380/0' }
    $match = [regex]::Match($RedisUrl, '://(?:[^@]*@)?(?<host>[^:/]+)(?::(?<port>\d+))?')
    $redisHost = if ($match.Success) { $match.Groups['host'].Value } else { '127.0.0.1' }
    $redisPort = if ($match.Success -and $match.Groups['port'].Value) { [int]$match.Groups['port'].Value } else { 6379 }

    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $client.Connect($redisHost, $redisPort)
        $RedisReady = $client.Connected
    } catch {
        $RedisReady = $false
    } finally {
        $client.Dispose()
    }

    if ($RedisReady) {
        Write-Host "[ OK ] Redis 可达 ${redisHost}:${redisPort}" -ForegroundColor Green
    } else {
        Write-Host "[WARN] Redis 不可达 ${redisHost}:${redisPort}" -ForegroundColor Yellow
        Write-Host '       真机链路 / Redis 并发压测将被 skip，其余用例照常执行。' -ForegroundColor Yellow
        Write-Host '       先启动 Redis（项目根目录「一键启动.bat」）可跑全量。' -ForegroundColor Yellow
    }
} else {
    Write-Host '[SKIP] 已按参数跳过 Redis 预检' -ForegroundColor DarkGray
}

# ---------------------------------------------------------------- 3. pytest
$pytestArgs = @(
    '-X', 'utf8', '-m', 'pytest', $TestDir,
    '-q', '--no-header', '-p', 'no:cacheprovider',
    '--junitxml', $JunitPath
)
if ($Keyword) {
    $pytestArgs += @('-k', $Keyword)
    Write-Host "[INFO] 只跑匹配关键字：$Keyword" -ForegroundColor DarkGray
}

Write-Host ''
Write-Host '------------------------------------------------------------' -ForegroundColor DarkGray
Write-Host ' 正在执行用例（失败明细实时输出，最后给出汇总）' -ForegroundColor DarkGray
Write-Host '------------------------------------------------------------' -ForegroundColor DarkGray
Write-Host ''

$stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
Push-Location $TestDir
try {
    # 注意：pytest 退出时 stderr 可能带它自己清理临时目录的噪声
    # （Windows 下 atexit 删不掉旧的 pytest-current 符号链接，PermissionError
    #   打到 stderr）。本脚本 $ErrorActionPreference='Stop'，会把子进程的
    #   stderr 当成 NativeCommandError 直接终止，结果是「测试明明全过、
    #   脚本却崩在 Tee-Object 上，退出码也不是 0」。这里只对本次调用放宽，
    #   判定依据仍然只有 pytest 自己的退出码，跟断言标准无关。
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Python @pytestArgs 2>&1 | Tee-Object -FilePath $LogPath
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousEap
    }
} finally {
    Pop-Location
    $stopwatch.Stop()
}

# ---------------------------------------------------------------- 4. 汇总
$summary = $null
if (Test-Path $JunitPath) {
    try {
        [xml]$xml = Get-Content $JunitPath -Encoding UTF8
        $suites = @($xml.testsuites.testsuite) | Where-Object { $_ }
        if (-not $suites) { $suites = @($xml.testsuite) | Where-Object { $_ } }
        if ($suites) {
            $summary = [pscustomobject]@{
                Tests    = ($suites | ForEach-Object { [int]$_.tests } | Measure-Object -Sum).Sum
                Failures = ($suites | ForEach-Object { [int]$_.failures } | Measure-Object -Sum).Sum
                Errors   = ($suites | ForEach-Object { [int]$_.errors } | Measure-Object -Sum).Sum
                Skipped  = ($suites | ForEach-Object { [int]$_.skipped } | Measure-Object -Sum).Sum
                Time     = [math]::Round(($suites | ForEach-Object { [double]$_.time } | Measure-Object -Sum).Sum, 2)
            }
        }
    } catch {
        Write-Host "[WARN] JUnit 报告解析失败：$($_.Exception.Message)" -ForegroundColor Yellow
    }
}

Write-Host ''
Write-Host '============================================================' -ForegroundColor Cyan
Write-Host '   汇总' -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan

if ($summary) {
    $summary | Format-List | Out-String | Write-Host
    if ($summary.Skipped -gt 0 -and -not $RedisReady -and -not $SkipEnvCheck) {
        Write-Host '[注意] 有跳过用例，多为 Redis 未启动导致（真机链路 / 并发压测）。' -ForegroundColor Yellow
    }
} else {
    Write-Host '（没有生成本地 JUnit 报告，请直接看上面的 pytest 输出）' -ForegroundColor Yellow
}

Write-Host "耗时    : $([math]::Round($stopwatch.Elapsed.TotalSeconds, 2)) 秒" -ForegroundColor Gray
Write-Host "日志    : $LogPath" -ForegroundColor Gray
Write-Host "报告    : $JunitPath" -ForegroundColor Gray
Write-Host ''

if ($exitCode -eq 0) {
    Write-Host '结果：全部通过' -ForegroundColor Green
} else {
    Write-Host "结果：存在失败（pytest 退出码 $exitCode），逐条明细见上面的日志" -ForegroundColor Red
}

if ($OpenReport) {
    Start-Process explorer.exe $ReportDir
}

exit $exitCode
