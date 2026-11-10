@echo off
setlocal EnableExtensions
title All-in-One Trading Super-Terminal
cd /d "%~dp0"

rem ===========================================================================
rem  One-click launcher
rem    run_terminal.bat                   -> web terminal  http://127.0.0.1:8800
rem    run_terminal.bat --start           -> web terminal + enable trading now
rem    run_terminal.bat headless          -> trading engine only (VPS mode)
rem    run_terminal.bat headless --start  -> headless + enable trading now
rem    run_terminal.bat demo              -> simulated market, no MT5 / money  :8810
rem    run_terminal.bat backtest --symbol XAUUSD --source mt5 --start 2024-01-01 --end 2024-06-30
rem  First run: creates .venv, installs requirements, creates .env from template.
rem  Later runs: reinstalls only when requirements.txt changes.
rem  The terminal restarts itself after a crash (TERMINAL_MAX_RESTARTS, default 20).
rem ===========================================================================

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo [ERROR] Python 3.11+ ^(64-bit^) was not found on PATH.
    echo         Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    %PY% -c "import sys,struct;sys.exit(0 if sys.version_info[:2]>=(3,11) and struct.calcsize('P')==8 else 1)"
    if errorlevel 1 (
        echo [ERROR] Python 3.11 or newer, 64-bit, is required ^(MetaTrader5 package^).
        pause
        exit /b 1
    )
    echo [SETUP] Creating virtual environment in .venv ...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Could not create the virtual environment.
        pause
        exit /b 1
    )
)
set "VPY=.venv\Scripts\python.exe"

set "REQ_HASH="
for /f "usebackq delims=" %%H in (`.venv\Scripts\python.exe -c "import hashlib;print(hashlib.sha256(open('requirements.txt','rb').read()).hexdigest())"`) do set "REQ_HASH=%%H"
set "OLD_HASH="
if exist ".venv\requirements.sha256" set /p OLD_HASH=<".venv\requirements.sha256"
if not "%REQ_HASH%"=="%OLD_HASH%" (
    echo [SETUP] Installing / updating dependencies - this can take a few minutes ...
    "%VPY%" -m pip install --upgrade pip
    "%VPY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Dependency installation failed. Check your internet connection and retry.
        pause
        exit /b 1
    )
    > ".venv\requirements.sha256" echo %REQ_HASH%
)

if not exist ".env" (
    copy /y ".env.example" ".env" >nul
    echo [SETUP] Created .env from .env.example - edit it with your MT5 and Telegram details.
)


set "MODE=web"
if /i "%~1"=="headless" set "MODE=headless"
if /i "%~1"=="demo" set "MODE=demo"
if /i "%~1"=="backtest" set "MODE=backtest"
set "ARGS="
if "%MODE%"=="web" goto :args_done
:collect
shift
if "%~1"=="" goto :args_done
set ARGS=%ARGS% %1
goto :collect
:args_done
if "%MODE%"=="web" set ARGS=%*

if "%MODE%"=="backtest" (
    "%VPY%" backtest.py %ARGS%
    goto :finish
)

if not defined TERMINAL_MAX_RESTARTS set "TERMINAL_MAX_RESTARTS=20"
set /a RESTARTS=0
:run
if "%MODE%"=="headless" (
    echo [START] Headless trading worker - press Ctrl+C to stop ...
    "%VPY%" background_worker.py %ARGS%
) else if "%MODE%"=="demo" (
    echo [START] DEMO terminal on a simulated market - press Ctrl+C to stop ...
    "%VPY%" demo.py %ARGS%
) else (
    echo [START] Web terminal - the browser opens automatically. Press Ctrl+C in this window to stop.
    "%VPY%" server.py %ARGS%
)
set "CODE=%ERRORLEVEL%"
if "%CODE%"=="0" goto :done
if "%CODE%"=="2" goto :finish
if "%CODE%"=="-1073741510" goto :done
set /a RESTARTS+=1
if %RESTARTS% GEQ %TERMINAL_MAX_RESTARTS% (
    echo [ERROR] Stopped after %RESTARTS% crashes in a row. Details: logs\terminal.log
    goto :finish
)
echo.
echo [WARN] The terminal stopped unexpectedly ^(exit code %CODE%^). Restart %RESTARTS%/%TERMINAL_MAX_RESTARTS% in 15 seconds - press Ctrl+C to cancel.
timeout /t 15 /nobreak >nul
goto :run

:done
endlocal
exit /b 0

:finish
if errorlevel 1 (
    echo.
    echo [ERROR] The terminal exited with an error. Details: logs\terminal.log
    pause
)
endlocal
