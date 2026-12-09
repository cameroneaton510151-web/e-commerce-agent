@echo off
title AI E-Commerce Platform - Celery Beat

set "ROOT=%~dp0"
cd /d "%ROOT%01_项目源码"
set "PY=%ROOT%00_运行环境\python虚拟环境\Scripts\python.exe"

echo ============================================================
echo   Celery Beat - Scheduler
echo ============================================================
echo.
echo Function: trigger the timeout order scan task every minute
echo Need: Redis running, and the worker window already open
echo.

"%PY%" -m celery -A tasks.celery_app beat -l info

pause
