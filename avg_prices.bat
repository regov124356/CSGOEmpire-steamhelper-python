@echo off
setlocal
cd /d "%~dp0"

REM ============================================================
REM   Avg purchase prices report
REM
REM   avg_prices.bat
REM       -> all items, 8-day window from db/avg_prices_window.sql
REM   avg_prices.bat "Glove Case"
REM       -> one item, last 7 days
REM   avg_prices.bat "Glove Case" 2026-07-20 2026-07-27
REM       -> one item, explicit range (dates are UTC)
REM
REM   Pauses at the end so double-clicking from Explorer keeps the
REM   window open. Pass /nopause as the LAST arg to skip that.
REM ============================================================

set "SERVICE=postgres"
set "CONTAINER=steamtrading-postgres-1"
set "PSQL=psql -U trader -d trading_steam -P pager=off"
set "NOPAUSE="

REM --- /nopause may sit in any position; strip it from the arg list ---
if /i "%~1"=="/nopause" ( set "NOPAUSE=1" & shift )
if /i "%~2"=="/nopause" set "NOPAUSE=1"
if /i "%~3"=="/nopause" set "NOPAUSE=1"
if /i "%~4"=="/nopause" set "NOPAUSE=1"

where docker >nul 2>&1
if errorlevel 1 (
    echo [ERROR] docker not found in PATH. Start Docker Desktop.
    set "RC=1"
    goto :end
)
docker info >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Docker daemon not responding - is Docker Desktop running?
    set "RC=1"
    goto :end
)

REM --- Start postgres only if it isn't already running ---
for /f %%i in ('docker ps -q --filter "name=^%CONTAINER%$"') do set "RUNNING=%%i"
if not defined RUNNING (
    echo [INFO] postgres not running - starting and waiting for healthy...
    docker compose up -d --wait %SERVICE%
    if errorlevel 1 (
        echo [ERROR] postgres did not become healthy.
        set "RC=1"
        goto :end
    )
)

if "%~1"=="" goto :window

REM --- Single item ---
set "ITEM=%~1"
set "FROM=%~2"
set "TO=%~3"
if "%FROM%"=="" set "FROM=now() - interval '7 days'"
if not "%~2"=="" set "FROM='%~2'::timestamp"
if "%TO%"=="" set "TO=now()"
if not "%~3"=="" set "TO='%~3'::timestamp"
if /i "%~2"=="/nopause" set "FROM=now() - interval '7 days'"
if /i "%~3"=="/nopause" set "TO=now()"

REM Double any single quotes in the item name so the SQL literal stays valid.
set "ITEM=%ITEM:'=''%"

echo [INFO] %ITEM%  from %FROM%  to %TO%
docker exec -i %CONTAINER% %PSQL% -c "SELECT * FROM get_avg_price('%ITEM%', (%FROM%)::timestamp, (%TO%)::timestamp);"
set "RC=%errorlevel%"
goto :end

:window
echo [INFO] All items, 8-day window (db/avg_prices_window.sql)
docker exec -i %CONTAINER% %PSQL% -f - < db\avg_prices_window.sql
set "RC=%errorlevel%"
goto :end

:end
if not defined NOPAUSE (
    echo.
    pause
)
exit /b %RC%
