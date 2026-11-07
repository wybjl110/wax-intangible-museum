@echo off
chcp 65001 >nul
cd /d "%~dp0"
title SRXZ - Stop Server

rem NOTE: keep this file ASCII-only with CRLF line endings.

set PY=
py -3 -c "print(1)" >nul 2>&1 && set PY=py -3
if not defined PY (
  python -c "print(1)" >nul 2>&1 && set PY=python
)

if not defined PY (
  echo [ERROR] Python not found - cannot stop via script.
  echo   Close the window that started the service, or
  echo   end the process listening on port 5000 manually.
  echo.
  pause
  exit /b 1
)

echo Stopping watchdog and backend...
%PY% watchdog.py --stop
echo.
echo Done. If port 5000 is still busy, end that process manually.
timeout /t 4 /nobreak >nul
exit /b 0