@echo off
rem SRXZ local MySQL 8.4 (visualization copy) - start server
rem Data dir: C:\Users\yueyue\srxz_mysql\data   Port: 3306
rem To auto-start on boot, run once as Administrator:
rem   "C:\Program Files\MySQL\MySQL Server 8.4\bin\mysqld.exe" --install SRXZ_MYSQL --defaults-file="C:\Users\yueyue\srxz_mysql\my.ini"
rem NOTE: keep this file ASCII-only (cmd parses .bat as GBK; UTF-8 Chinese comments corrupt parsing)
rem NOTE: findstr treats a space inside the pattern as OR of two patterns,
rem       so ":3306 .*LISTENING" also matches ANY listening port -> false
rem       "already running". Filter in two pipe stages instead.
set MYSQLBIN=C:\Program Files\MySQL\MySQL Server 8.4\bin
netstat -ano | findstr ":3306" | findstr "LISTENING" >nul 2>nul
if %errorlevel%==0 (
    echo MySQL already running on 3306.
    exit /b 0
)
start "SRXZ_MYSQL" /min "%MYSQLBIN%\mysqld.exe" --defaults-file="C:\Users\yueyue\srxz_mysql\my.ini"
rem delay: use ping trick (System32 timeout.exe can be shadowed by Git Bash GNU timeout on PATH)
ping -n 5 127.0.0.1 >nul
netstat -ano | findstr ":3306" | findstr "LISTENING" >nul 2>nul
if %errorlevel%==0 (
    echo MySQL started. Connect: host 127.0.0.1, port 3306, db srxz_search
) else (
    echo MySQL failed to start. Check C:\Users\yueyue\srxz_mysql\data for logs.
    exit /b 1
)
