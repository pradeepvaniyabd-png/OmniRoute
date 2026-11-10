@echo off
setlocal EnableExtensions
set "TASK=QuantSuperTerminal"
set "FOUND="
schtasks /Query /TN "%TASK%" >nul 2>nul && (
    schtasks /Delete /TN "%TASK%" /F >nul && set "FOUND=1" && echo [OK] Scheduled task "%TASK%" removed.
)
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\%TASK%.cmd"
if exist "%STARTUP%" (
    del "%STARTUP%" && set "FOUND=1" && echo [OK] Startup entry removed.
)
if not defined FOUND echo Nothing to remove - autostart was not installed.
endlocal
