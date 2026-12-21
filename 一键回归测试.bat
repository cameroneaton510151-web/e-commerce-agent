@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -X utf8 -m pytest 02_测试与压测 -p no:cacheprovider -ra
set "RC=%errorlevel%"
if not "%RC%"=="0" pause
exit /b %RC%
