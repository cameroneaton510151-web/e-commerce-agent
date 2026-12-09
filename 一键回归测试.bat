@echo off
title AI E-Commerce Platform - Regression Suite

rem NOTE: keep this file pure ASCII.
rem The folder name "02_测试与压测" is not ASCII, so we locate the ps1 via
rem a wildcard instead of hardcoding the Chinese path (avoids codepage mess).

set "ROOT=%~dp0"
set "PS=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
set "SCRIPT="
for /d %%D in ("%ROOT%02_*") do if exist "%%~fD\run_regression.ps1" set "SCRIPT=%%~fD\run_regression.ps1"

if not defined SCRIPT (
    echo [FAIL] run_regression.ps1 not found under %ROOT%02_*\
    pause
    exit /b 2
)

echo ============================================================
echo    Regression Suite - all pytest cases in 02_test
echo ============================================================
echo.
echo What it does:
echo   1. checks python (project venv) and pytest
echo   2. checks Redis on the port from REDIS_URL (default 6380)
echo      - if Redis is down, worker/redis cases are SKIPPED, rest still run
echo   3. runs every test file, writes junit xml + log into 02_test\_reports
echo.
echo Exit code: 0 = pass, 1 = failures, 2 = environment problem
echo.

"%PS%" -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%" %*
set "CODE=%ERRORLEVEL%"

echo.
if "%CODE%"=="0" (
    echo [RESULT] ALL TESTS PASSED
) else if "%CODE%"=="2" (
    echo [RESULT] ENVIRONMENT NOT READY - see messages above
) else (
    echo [RESULT] TESTS FAILED - open 02_test\_reports for details
)

echo.
pause
exit /b %CODE%
