@echo off
chcp 65001 >nul
cd /d "%~dp0"
title SRXZ - Start Server

rem ============================================================
rem  One-click start. Double-click this file.
rem  Then open the printed URL in your browser.
rem  Service keeps running after you close this window.
rem  NOTE: keep this file ASCII-only with CRLF line endings.
rem ============================================================

echo ============================================
echo    SRXZ - Ethnic Pattern Digital Gene Bank
echo ============================================
echo.

rem ---------- standalone exe first (no Python needed) ----------
if exist "SRXZ-standalone.exe" (
  echo [1/4] Using SRXZ-standalone.exe ^(no Python needed^)
  start "" "SRXZ-standalone.exe"
  goto waitloop
)

rem ---------- self-heal: rebuild .venv from bundled CPython ----------
rem Makes the whole project folder portable: if .venv was not copied over,
rem recreate it from runtime\python (python-build-standalone, no system
rem Python needed). Must run BEFORE the interpreter probe below so that
rem the newly created .venv wins as candidate 0.
if not exist "%~dp0.venv\Scripts\python.exe" (
  if exist "%~dp0runtime\python\python.exe" (
    echo [0/4] .venv missing - rebuilding from bundled CPython...
    "%~dp0runtime\python\python.exe" -m venv "%~dp0.venv"
    if errorlevel 1 (
      echo [ERROR] Failed to rebuild .venv from runtime\python.
      pause
      exit /b 1
    )
  )
)

rem ---------- locate python ----------
rem WHY WE CANNOT TRUST py / python BLINDLY:
rem   Windows ships a 0-byte "Microsoft Store placeholder" python.exe at
rem   %LOCALAPPDATA%\Microsoft\WindowsApps\python.exe . It sometimes
rem   returns 0, sometimes opens the Store, and `python -c "print(1)"`
rem   may "succeed" while being unable to run any script. The bat probe
rem   then passes, `import flask` fails later, and a double-click looks
rem   like "window flashes / nothing happens".
rem   So we probe in order: project .venv -> py launcher -> known install
rem   paths -> PATH python. Every candidate is validated by actually
rem   running `import sys`, which the placeholder cannot pass.
set PY=
set PYSRC=

rem 0) project-local .venv (preferred: deps preinstalled, pinned to project)
if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" -c "import sys" >nul 2>&1 && set "PY=%~dp0.venv\Scripts\python.exe" && set "PYSRC=project .venv"
)

rem 1) py launcher (second choice, if present)
if not defined PY (
  py -3 -c "import sys" >nul 2>&1 && set "PY=py -3" && set "PYSRC=py launcher"
)

rem 2) known install paths (WorkBuddy bundled, uv, official installer defaults)
if not defined PY (
  for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%ProgramFiles%\Python313\python.exe"
    "%ProgramFiles%\Python312\python.exe"
    "%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe"
    "%APPDATA%\uv\python\cpython-3.12.16-windows-x86_64-none\python.exe"
  ) do (
    if not defined PY (
      if exist "%%~fP" (
        "%%~fP" -c "import sys" >nul 2>&1 && set "PY=%%~fP"
        if defined PY set "PYSRC=known path"
      )
    )
  )
)

rem 3) PATH python / python3 (last resort; placeholder is rejected by import sys)
if not defined PY (
  python -c "import sys" >nul 2>&1 && set "PY=python" && set "PYSRC=PATH python"
)
if not defined PY (
  python3 -c "import sys" >nul 2>&1 && set "PY=python3" && set "PYSRC=PATH python3"
)

if not defined PY (
  echo [ERROR] Python was not found on this computer.
  echo.
  echo   Tip: this machine has the Microsoft Store "python" placeholder, which
  echo        looks like python but cannot run scripts. Install real Python:
  echo.
  echo   Option A  Install Python 3.10+ from
  echo             https://www.python.org/downloads/
  echo             IMPORTANT: tick "Add python.exe to PATH"
  echo             during setup, otherwise this will fail again.
  echo.
  echo   Option B  Ask the sender for SRXZ-standalone.exe
  echo             which needs no Python at all.
  echo.
  pause
  exit /b 1
)

echo [1/4] Python found (%PYSRC%): %PY%
%PY% -c "import sys;print('       version',sys.version.split()[0],'@',sys.executable)"

rem ---------- dependencies ----------
%PY% -c "import flask, flask_cors, numpy, PIL, requests, dotenv" >nul 2>&1
if errorlevel 1 (
  echo [2/4] Installing core dependencies, please wait 1-5 minutes...
  rem Only the core set: requirements.txt also lists cn_clip/torch/etc.
  rem (~3GB, Windows lmdb has no wheel there) which are optional and
  rem degrade to keyword search when absent.
  %PY% -m pip install -r requirements-core.txt -i https://mirrors.aliyun.com/pypi/simple
  if errorlevel 1 (
    %PY% -m pip install -r requirements-core.txt
  )
  %PY% -c "import flask, flask_cors, numpy, PIL, requests, dotenv" >nul 2>&1
  if errorlevel 1 (
    echo.
    echo [ERROR] Dependency install failed.
    echo   Try manually in a terminal:
    echo     %PY% -m pip install -r requirements-core.txt
    echo.
    pause
    exit /b 1
  )
) else (
  echo [2/4] Dependencies OK
)

rem ---------- .env ----------
if not exist ".env" (
  copy /y ".env.example" ".env" >nul
  echo [3/4] .env created from template
) else (
  echo [3/4] .env found
)

rem ---------- report key status ----------
%PY% -c "import os;from dotenv import load_dotenv;load_dotenv();a=bool((os.getenv('ARK_API_KEY') or os.getenv('VOLC_SK') or os.getenv('VOLC_AK') or '').strip());d=bool((os.getenv('DEEPSEEK_API_KEY') or '').strip());print('       Volcengine ARK key :','SET' if a else 'MISSING - AI image gen unavailable');print('       DeepSeek key       :','SET' if d else 'MISSING - AI Q&A unavailable')"

rem ---------- launch ----------
echo [4/4] Starting backend...
if not defined PY goto waitloop
rem NOTE on flags:
rem   "/b" is FORBIDDEN here. It runs the child in the SAME console, so
rem   closing this window also kills the watchdog and its 6s self-healing.
rem   Plain "start" (no /b) opens a separate console that SURVIVES this
rem   window closing - that is what we rely on.
rem --install sets up logon autostart (Startup folder VBS, no admin needed).
rem   Failure there is not fatal; the watchdog below still works.
%PY% watchdog.py --install
start "SRXZ Watchdog" %PY% watchdog.py --ensure

:waitloop
set /a N=0
:wait
timeout /t 1 /nobreak >nul
set /a N+=1
%PY% -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:5000/api/ai/health',timeout=2).read()" >nul 2>&1
if not errorlevel 1 goto ready
if %N% lss 45 goto wait

echo.
echo [WARN] Backend not ready in 45s.
echo   Check logs\server.log for details.
echo.
pause
exit /b 1

:ready
start "" "http://127.0.0.1:5000"
echo.
echo ============================================
echo   READY - your browser should now open.
echo.
echo   If it did not open, just visit:
echo     http://127.0.0.1:5000
echo.
echo   Keep this file's service running. You may
echo   close this window; the backend keeps going
echo   and restarts itself if it ever crashes.
echo.
echo   To stop the service: run stop_server.bat
echo   Logs: logs\watchdog.log
echo ============================================
echo.
timeout /t 5 /nobreak >nul
exit /b 0