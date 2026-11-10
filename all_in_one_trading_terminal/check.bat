@echo off
setlocal EnableExtensions
cd /d "%~dp0"
rem  Local quality gate (same checks as CI): lint, unit tests, JavaScript syntax.
set "VPY=.venv\Scripts\python.exe"
if not exist "%VPY%" set "VPY=python"
"%VPY%" -m pip install -q -r requirements-dev.txt || goto :fail
"%VPY%" -m ruff check --select E9,F,B,W605,PLE --ignore B008,B905,B023 . || goto :fail
"%VPY%" -m pytest -q || goto :fail
where node >nul 2>nul && (
    "%VPY%" scripts\check_js.py || goto :fail
) || echo [SKIP] Node.js not installed - JavaScript syntax check skipped.
echo.
echo [OK] All checks passed.
exit /b 0
:fail
echo.
echo [FAIL] A check failed - see the output above.
exit /b 1
