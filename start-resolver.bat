@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Request-Queue resolver

set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo [1/2] First run: creating a private Python environment...
  where uv >nul 2>nul
  if not errorlevel 1 (
    uv venv --seed .venv
    uv pip install --python "%PY%" yt-dlp
  ) else (
    py -3 -m venv .venv 2>nul || python -m venv .venv
    if exist "%PY%" "%PY%" -m pip install --upgrade pip yt-dlp
  )
  if not exist "%PY%" (
    echo.
    echo [!] Could not create .venv. Install Python 3.10+ or uv, then run this again.
    pause
    exit /b 1
  )
) else (
  rem Keep yt-dlp current: when YouTube changes something, a stale yt-dlp is what breaks
  rem first. Gated on a 3s reachability probe and bounded retries, so a dead or captive
  rem network costs a few seconds at worst instead of holding the window closed - and it
  rem is never fatal: the resolver starts on whatever yt-dlp is already installed.
  "%PY%" -c "import socket; socket.create_connection(('pypi.org',443),3).close()" >nul 2>nul
  if not errorlevel 1 (
    where uv >nul 2>nul
    if not errorlevel 1 (
      set "UV_HTTP_TIMEOUT=8"
      uv pip install --python "%PY%" --upgrade yt-dlp >nul 2>&1
    ) else (
      "%PY%" -m pip install --upgrade --disable-pip-version-check --timeout 5 --retries 1 yt-dlp >nul 2>&1
    )
  ) else (
    echo [i] no network: skipping the yt-dlp update
  )
  "%PY%" -c "import yt_dlp" >nul 2>nul
  if errorlevel 1 (
    echo [!] yt-dlp is not usable in .venv - delete the folder and run this file again.
  )
)

echo [2/2] Starting resolver...
echo.
"%PY%" "%~dp0resolver.py" --port 8765
echo.
echo Resolver stopped.
pause
