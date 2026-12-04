@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Request-Queue doctor

rem Prints what this copy needs and what it found, then waits so the window can be read.

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

"%PY%" "%~dp0doctor.py"
echo.
pause
