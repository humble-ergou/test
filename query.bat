@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 12306 Second Class Query
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] .venv\Scripts\python.exe not found.
  echo Read README.md and install the dependencies first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" "grab_12306.py" --query-only %*
set "RC=%ERRORLEVEL%"
echo.
echo Exit code: %RC%
pause
endlocal & exit /b %RC%
