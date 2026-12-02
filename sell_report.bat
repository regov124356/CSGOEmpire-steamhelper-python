@echo off
setlocal
cd /d "%~dp0"

REM ============================================================
REM   Co i po ile sprzedac z inventory na CSFloat
REM
REM   sell_report.bat                        -> tabela, WSZYSTKIE konta
REM   sell_report.bat --account turkey_regginov  -> tylko jedno konto
REM   sell_report.bat --min-spread-pct 1     -> podbijaj listing gdy spread > 1%%
REM   sell_report.bat --hold-days 7          -> dlugosc trade holdu (domyslnie 7)
REM   sell_report.bat --current-window       -> koszt z trwajacego okna 8-dniowego
REM   sell_report.bat --no-stall             -> pomin sprawdzanie wystawionych
REM   sell_report.bat --json                 -> surowy JSON
REM
REM   Pauzuje na koncu (dwuklik z Explorera). /nopause zeby pominac.
REM ============================================================

set "CONTAINER=steamtrading-postgres-1"
set "PY=.venv\Scripts\python.exe"
set "NOPAUSE="

REM --- /nopause moze stac gdziekolwiek; wyciagamy go z listy argumentow ---
set "ARGS="
:parse
if "%~1"=="" goto :ready
if /i "%~1"=="/nopause" (
    set "NOPAUSE=1"
) else (
    set "ARGS=%ARGS% %1"
)
shift
goto :parse

:ready
if not exist "%PY%" (
    echo [ERROR] venv python nie znaleziony w %PY%
    echo         Utworz:    python -m venv .venv
    echo         Zainstaluj: .venv\Scripts\python -m pip install -r requirements.txt
    set "RC=1"
    goto :end
)

where docker >nul 2>&1
if errorlevel 1 (
    echo [ERROR] docker nie w PATH. Uruchom Docker Desktop.
    set "RC=1"
    goto :end
)
docker info >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Docker daemon nie odpowiada - czy Docker Desktop dziala?
    set "RC=1"
    goto :end
)

REM --- postgres tylko jesli jeszcze nie stoi ---
for /f %%i in ('docker ps -q --filter "name=^%CONTAINER%$"') do set "RUNNING=%%i"
if not defined RUNNING (
    echo [INFO] postgres nie dziala - startuje i czekam na healthy...
    docker compose up -d --wait postgres
    if errorlevel 1 (
        echo [ERROR] postgres nie wstal.
        set "RC=1"
        goto :end
    )
)

REM Aplikacja chodzi natywnie, wiec localhost celuje w wystawiony port kontenera
REM (tak samo jak run.bat). Reszta creds z .env / config.json.
set "DB_HOST=localhost"

"%PY%" sell_report.py%ARGS%
set "RC=%errorlevel%"

:end
if not defined NOPAUSE (
    echo.
    pause
)
exit /b %RC%
