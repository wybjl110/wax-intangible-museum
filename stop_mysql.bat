@echo off
rem SRXZ local MySQL 8.4 - graceful shutdown via mysqladmin
set MYSQLBIN=C:\Program Files\MySQL\MySQL Server 8.4\bin
"%MYSQLBIN%\mysqladmin.exe" -uroot -pSrxzMysql_2026 --protocol=TCP -h 127.0.0.1 shutdown 2>nul
if %errorlevel%==0 (
    echo MySQL stopped.
) else (
    echo MySQL was not running or shutdown failed.
)
