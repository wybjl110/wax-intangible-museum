@echo off
chcp 65001 >nul
cd /d "%~dp0"
title SRXZ - Stop Server

rem NOTE: keep this file ASCII-only with CRLF line endings.

rem Probe order and validation must match start_server.bat:
rem   project .venv -> py launcher -> known install paths -> PATH python.
rem Every candidate is validated by really running `import sys`.
rem The Microsoft Store 0-byte placeholder python.exe can pass
rem `python -c "print(1)"` (it just opens the Store), so that probe
rem was silently selecting a python that cannot run watchdog.py --
rem "stop" then did nothing. `import sys` rejects the placeholder.
set PY=
set PYSRC=

if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" -c "import sys" >nul 2>&1 && set "PY=%~dp0.venv\Scripts\python.exe" && set "PYSRC=project .venv"
)

if not defined PY (
  py -3 -c "import sys" >nul 2>&1 && set "PY=py -3" && set "PYSRC=py launcher"
)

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

if not defined PY (
  python -c "import sys" >nul 2>&1 && set "PY=python" && set "PYSRC=PATH python"
)
if not defined PY (
  python3 -c "import sys" >nul 2>&1 && set "PY=python3" && set "PYSRC=PATH python3"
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