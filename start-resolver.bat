@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Request-Queue resolver

set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo [1/3] First run: creating a private Python environment...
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
  rem Keep yt-dlp current: when the site changes something, a stale yt-dlp breaks first.
  rem The probe keeps a dead or captive network from holding the window closed, and the
  rem update is never fatal: the resolver starts on whatever yt-dlp is already installed.
  echo [1/3] Checking for a yt-dlp update...
  "%PY%" -c "import socket; socket.create_connection(('pypi.org',443),3).close()" >nul 2>nul
  if errorlevel 1 (
    echo       no network: keeping the installed yt-dlp
  ) else (
    where uv >nul 2>nul
    if not errorlevel 1 (
      set "UV_HTTP_TIMEOUT=8"
      uv pip install --python "%PY%" --upgrade yt-dlp
    ) else (
      "%PY%" -m pip install --upgrade --disable-pip-version-check --timeout 5 --retries 1 yt-dlp
    )
  )
)

echo [2/3] Checking yt-dlp...
  "%PY%" -c "import yt_dlp; print('      yt-dlp', yt_dlp.version.__version__)" 2>nul
if errorlevel 1 (
  echo.
  echo [!] yt-dlp is not installed, so entries cannot be looked up or played.
  echo     - if this machine has no internet: download yt-dlp.exe from its github
  echo       releases and put it next to resolver.py, or
  echo     - connect it to the internet and run this file again.
  echo     doctor.bat in this folder prints the details.
  echo.
)

echo [3/3] Starting resolver...
echo.
"%PY%" "%~dp0resolver.py" --port 8765
echo.
echo Resolver stopped.
pause
