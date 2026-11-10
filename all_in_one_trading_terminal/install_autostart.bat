@echo off
setlocal EnableExtensions
cd /d "%~dp0"
rem ===========================================================================
rem  Start the terminal automatically when you log in to Windows.
rem    install_autostart.bat                  -> web terminal at logon
rem    install_autostart.bat headless --start -> trading engine only, trading on (VPS)
rem  Uses Task Scheduler (1-minute delay so MT5 and the network are up); falls back
rem  to the Startup folder when Task Scheduler is not allowed. Undo: uninstall_autostart.bat
rem  On a VPS also enable automatic Windows logon - MT5 needs a logged-in desktop.
rem ===========================================================================
set "TASK=QuantSuperTerminal"
set "LAUNCHER=%~dp0run_terminal.bat"
schtasks /Create /TN "%TASK%" /TR "\"%LAUNCHER%\" %*" /SC ONLOGON /DELAY 0001:00 /RL LIMITED /F >nul 2>nul
if not errorlevel 1 (
    echo [OK] Task "%TASK%" created - the terminal starts 1 minute after you log in.
    echo      Arguments: %*
    goto :end
)
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
if not exist "%STARTUP%" (
    echo [ERROR] Could not create a scheduled task and the Startup folder was not found.
    echo         Right-click this file and choose "Run as administrator".
    pause
    exit /b 1
)
> "%STARTUP%\%TASK%.cmd" (
    echo @echo off
    echo timeout /t 60 /nobreak ^>nul
    echo start "Quant Super-Terminal" /min "%LAUNCHER%" %*
)
echo [OK] Added "%TASK%.cmd" to your Startup folder - the terminal starts 1 minute after logon.
:end
endlocal
