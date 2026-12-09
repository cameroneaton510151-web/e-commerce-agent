@echo off

title AI E-Commerce Platform - One Click Start

set "ROOT=%~dp0"
cd /d "%ROOT%"
set "PY=%ROOT%00_运行环境\python虚拟环境\Scripts\python.exe"
set "SRC=%ROOT%01_项目源码"

echo ============================================================
echo          AI E-Commerce Platform - One Click Start
echo ============================================================
echo.

REM ---------- 1. check virtual environment ----------
if not exist "%PY%" (
    echo [ERROR] Python virtual environment not found.
    echo         Expected path: %PY%
    echo.
    echo Create it first:
    echo    python -m venv "00_运行环境\python虚拟环境"
    echo    "00_运行环境\python虚拟环境\Scripts\python.exe" -m pip install -r "00_运行环境\requirements.txt"
    echo.
    pause
    exit /b 1
)
echo [1/5] Virtual environment OK

REM ---------- 2. check dependencies ----------
"%PY%" -c "import fastapi, sqlalchemy, uvicorn" 2>nul
if errorlevel 1 (
    echo [2/5] Dependencies missing, installing...
    "%PY%" -m pip install -r "00_运行环境\requirements.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies. Please check your network.
        pause
        exit /b 1
    )
) else (
    echo [2/5] Dependencies OK
)

REM ---------- 3. ensure MySQL / Redis are running (production mode) ----------
echo [3/5] Ensuring MySQL / Redis services...
set "MYSQLD=C:\mysql8-3307\bin\mysqld.exe"
set "MYINI=C:\mysql8-3307\my.ini"
set "REDISD=C:\redis-6380\redis-server.exe"
set "REDISCONF=C:\redis-6380\redis-6380.conf"

netstat -ano | findstr /R /C:"127.0.0.1:3307 .*LISTENING" >nul 2>&1
if errorlevel 1 (
    if exist "%MYSQLD%" (
        echo   [INFO] Starting MySQL 8 on port 3307 ...
        start "MySQL-3307" /min "%MYSQLD%" --defaults-file="%MYINI%"
        call :wait_port 3307 30
    ) else (
        echo   [INFO] MySQL not installed at C:\mysql8-3307 - will fall back to SQLite.
    )
) else (
    echo   MySQL already running on 3307
)

netstat -ano | findstr /R /C:"127.0.0.1:6380 .*LISTENING" >nul 2>&1
if errorlevel 1 (
    if exist "%REDISD%" (
        echo   [INFO] Starting Redis on port 6380 ...
        start "Redis-6380" /min "%REDISD%" "%REDISCONF%"
        call :wait_port 6380 15
    ) else (
        echo   [INFO] Redis not installed at C:\redis-6380 - cache will degrade to in-process dict.
    )
) else (
    echo   Redis already running on 6380
)

REM ---------- 4. check database connection ----------
echo [4/5] Checking database connection...
"%PY%" -c "import sys; sys.path.insert(0,'01_项目源码'); from db import engine; from sqlalchemy import text; c=engine.connect(); c.execute(text('SELECT 1')); c.close()" 2>nul
if errorlevel 1 goto use_sqlite
echo   MySQL is reachable - running in MySQL mode
goto db_ready

:use_sqlite
echo.
echo   [INFO] MySQL is not reachable on 127.0.0.1:3307.
echo          Falling back to local SQLite demo mode (zero dependency).
echo          Data file: 03_数据\电商数据库.db
echo          Every API below works in this mode.
echo.
set "DB_BACKEND=sqlite"
"%PY%" -c "import sys; sys.path.insert(0,'01_项目源码'); from db import create_tables; create_tables(); print('  tables created')"
"%PY%" "03_数据\seed_products.py"
if errorlevel 1 echo   [WARN] Seeding demo data failed, rerun 03_数据\seed_products.py manually

:db_ready

REM ---------- 4. start service ----------
echo [5/5] Starting service...

setlocal enabledelayedexpansion
set "PORT=8000"
call :pick_port
endlocal & set "PORT=%PORT%"

echo.
echo ------------------------------------------------------------
echo   API docs  :  http://127.0.0.1:%PORT%/docs
echo   Health    :  http://127.0.0.1:%PORT%/health
echo   Stop      :  press Ctrl+C in this window
echo ------------------------------------------------------------
echo.
echo Service is starting, browser will open in 3 seconds...
start "" /b cmd /c "timeout /t 3 >nul && start http://127.0.0.1:%PORT%/docs"

cd /d "%SRC%"
"%PY%" -m uvicorn main:app --host 127.0.0.1 --port %PORT% --reload

echo.
echo Service stopped
pause

exit /b 0

REM ---------- helpers ----------
:wait_port
set "__P=%~1"
set /a "__N=%~2"
:wait_port_loop
if %__N% leq 0 exit /b 0
timeout /t 1 >nul
netstat -ano | findstr /R /C:"127.0.0.1:%__P% .*LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo   port %__P% is ready
    exit /b 0
)
set /a __N-=1
goto wait_port_loop

:pick_port
if not defined TRY set "TRY=%PORT%"
:pick_loop
netstat -ano | findstr /R /C:"127.0.0.1:%TRY% .*LISTENING" >nul 2>&1
if errorlevel 1 (
    set "PORT=%TRY%"
    exit /b 0
)
set /a TRY+=1
if %TRY% gtr 8010 (
    set "PORT=8000"
    echo   [WARN] Ports 8000-8010 all busy, will try 8000 anyway.
    exit /b 0
)
goto pick_loop
