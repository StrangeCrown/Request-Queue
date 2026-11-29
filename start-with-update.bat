@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Request-Queue (update + start)

rem The launcher for the machine you stream from: it installs the newest published release
rem first. start-resolver.bat starts what is already on disk, which is what a working copy
rem wants.

set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" goto start
echo [1/2] Looking for a newer release...
"%PY%" "%~dp0update.py"
if errorlevel 2 (
  echo.
  echo [!] Stopping: files in this folder were edited after the last install.
  echo     Put them back, or delete update.state to accept them.
  pause
  exit /b 1
)
echo.

:start
call "%~dp0start-resolver.bat"
