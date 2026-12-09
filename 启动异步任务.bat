@echo off
title AI E-Commerce Platform - Celery Worker

set "ROOT=%~dp0"
cd /d "%ROOT%01_项目源码"
set "PY=%ROOT%00_运行环境\python虚拟环境\Scripts\python.exe"
set "PATH=%ROOT%00_运行环境\python虚拟环境\Scripts;%PATH%"

echo ============================================================
echo    Celery Worker - Redis must be running
echo ============================================================
echo.
echo Two windows are required:
echo   this window  = worker, the one doing the job
echo   another one  = beat, the scheduler, triggers timeout scan every minute
echo.
echo Note: on Windows you must pass --pool=solo, otherwise handle errors appear
echo.

"%PY%" -m celery -A tasks.celery_app worker --pool=solo -l info

pause
