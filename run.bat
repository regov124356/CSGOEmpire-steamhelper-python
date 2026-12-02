@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo   SteamTrading bot  (DB+Redis in Docker, app native)
echo ============================================

REM --- venv python (has the deps: asyncpg, redis, aiohttp, steampy...) ---
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [ERROR] venv python not found at %PY%
    echo         Create:  python -m venv .venv
    echo         Install: .venv\Scripts\python -m pip install -r requirements.txt
    pause
    exit /b 1
)

REM --- Docker must be up (DB + price bus run as containers) ---
where docker >nul 2>&1
if errorlevel 1 (
    echo [ERROR] docker not found in PATH. Start Docker Desktop.
    pause
    exit /b 1
)
docker info >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Docker daemon not responding - is Docker Desktop running?
    pause
    exit /b 1
)

REM --- Free port 6379 from any stale standalone redis (compose binds it) ---
docker rm -f redis >nul 2>&1

REM --- Start ONLY postgres + redis, wait until both are healthy ---
echo [INFO] Starting postgres + redis (waiting for healthy)...
docker compose up -d --wait postgres redis
if errorlevel 1 (
    echo [ERROR] postgres/redis did not become healthy.
    pause
    exit /b 1
)
echo [INFO] DB + Redis are up.

REM --- App runs NATIVELY so Steam login egresses over the host's IPv6
REM     (a container is IPv4-only and Steam currently rate-limits that path).
REM     localhost points at the exposed container ports; creds + BOT_USER come
REM     from .env (loaded via load_dotenv in main.py).
set "DB_HOST=localhost"
set "REDIS_HOST=localhost"

REM --- Dashboard (http://127.0.0.1:8080) in its own window, unless already up ---
netstat -ano | findstr /r /c:":8080 .*LISTENING" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Starting dashboard: http://127.0.0.1:8080
    start "SteamTrading dashboard" /min "%PY%" dashboard.py
) else (
    echo [INFO] Dashboard already running on :8080
)

echo [INFO] Launching app natively (TradeBot + isolated bidder)...
echo.
:run
"%PY%" main.py
REM Exit code 3 = "Restart" pressed on the dashboard -> relaunch.
if "%errorlevel%"=="3" (
    echo.
    echo [INFO] Restart requested from the dashboard - relaunching in 3s...
    timeout /t 3 /nobreak >nul
    goto run
)

echo.
echo [INFO] App exited. (postgres + redis containers keep running)
echo        Stop them with:  docker compose stop postgres redis
pause
endlocal
