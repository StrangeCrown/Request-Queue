@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Request-Queue (update + start)

rem This is the launcher for the machine you stream from: it pulls the newest commit first.
rem start-resolver.bat is the same thing without the update, for a working copy.

set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" goto start
echo [1/2] Checking for a newer version on github...
"%PY%" "%~dp0update.py"
if errorlevel 2 (
  echo.
  echo [!] Stopping: this folder has staged changes. Commit or unstage them first.
  pause
  exit /b 1
)
echo.

:start
call "%~dp0start-resolver.bat"
