@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PY=C:\Users\yueyue\.workbuddy\binaries\python\envs\default\Scripts\python.exe
start /min cmd /c "ping -n 4 127.0.0.1 >nul & start "" http://127.0.0.1:5000"
if exist "%PY%" (
  "%PY%" server.py
) else (
  python server.py
)
echo.
echo Server stopped. URL: http://127.0.0.1:5000
pause
