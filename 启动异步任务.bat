@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
cd /d "01_项目源码"
"%PY%" -X utf8 -m celery -A tasks.celery_app worker --pool=solo -l info
set "RC=%errorlevel%"
if not "%RC%"=="0" pause
exit /b %RC%
