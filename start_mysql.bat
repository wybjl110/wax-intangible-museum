@echo off
rem SRXZ local MySQL 8.4 (visualization copy) - start server
rem Data dir: C:\Users\yueyue\srxz_mysql\data   Port: 3306
rem To auto-start on boot, run once as Administrator:
rem   "C:\Program Files\MySQL\MySQL Server 8.4\bin\mysqld.exe" --install SRXZ_MYSQL --defaults-file="C:\Users\yueyue\srxz_mysql\my.ini"
set MYSQLBIN=C:\Program Files\MySQL\MySQL Server 8.4\bin
netstat -ano | findstr ":3306 .*LISTENING" >nul 2>nul
if %errorlevel%==0 (
    echo MySQL already running on 3306.
    exit /b 0
)
start "SRXZ_MYSQL" /min "%MYSQLBIN%\mysqld.exe" --defaults-file="C:\Users\yueyue\srxz_mysql\my.ini"
timeout /t 4 /nobreak >nul
netstat -ano | findstr ":3306 .*LISTENING" >nul 2>nul
if %errorlevel%==0 (
    echo MySQL started. Connect: host 127.0.0.1, port 3306, db srxz_search
) else (
    echo MySQL failed to start. Check C:\Users\yueyue\srxz_mysql\data for logs.
    exit /b 1
)
