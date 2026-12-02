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

rem ---------- locate python ----------
set PY=
py -3 -c "print(1)" >nul 2>&1 && set PY=py -3
if not defined PY (
  python -c "print(1)" >nul 2>&1 && set PY=python
)
if not defined PY (
  echo [ERROR] Python was not found on this computer.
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

echo [1/4] Python found: %PY%
%PY% -c "import sys;print('       version',sys.version.split()[0])"

rem ---------- dependencies ----------
%PY% -c "import flask, flask_cors, numpy, PIL, requests, dotenv" >nul 2>&1
if errorlevel 1 (
  echo [2/4] Installing dependencies, please wait 1-5 minutes...
  %PY% -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
  if errorlevel 1 (
    %PY% -m pip install -r requirements.txt
  )
  %PY% -c "import flask, flask_cors, numpy, PIL, requests, dotenv" >nul 2>&1
  if errorlevel 1 (
    echo.
    echo [ERROR] Dependency install failed.
    echo   Try manually in a terminal:
    echo     %PY% -m pip install -r requirements.txt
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