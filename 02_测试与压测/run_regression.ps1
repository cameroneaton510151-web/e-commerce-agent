param([string]$Filter = "")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }
$reports = Join-Path $PSScriptRoot "_reports"
New-Item -ItemType Directory -Path $reports -Force | Out-Null
$options = @("-X", "utf8", "-m", "pytest", $PSScriptRoot, "-p", "no:cacheprovider", "-ra", "--junitxml=$reports\results.xml")
if ($Filter) { $options += @("-k", $Filter) }
& $python @options
exit $LASTEXITCODE
