@echo off
rem Start local MySQL (if needed) and the Waitress web server for demo.
cd /d "%~dp0"

netstat -ano | findstr /R /C:":3306 .*LISTENING" >nul
if errorlevel 1 (
  if exist "D:/nsx/mysql_local/data" (
    echo [1/2] Starting local MySQL instance in a new window...
    start "Local MySQL (food_db)" "C:/Program Files/MySQL/MySQL Server 8.0/bin/mysqld.exe" --datadir="D:/nsx/mysql_local/data" --port=3306 --bind-address="::1,127.0.0.1" --skip-log-bin --skip-name-resolve --pid-file="D:/nsx/mysql_local/mysqld.pid" --console
    timeout /t 4 /nobreak >nul
  ) else (
    echo [WARN] MySQL is not listening on 3306 and D:/nsx/mysql_local/data was not found.
    echo        Please start your MySQL service first.
  )
)

echo [2/2] Starting web server at http://127.0.0.1:5000 ...
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] .venv not found. Please create it and install requirements first.
  pause
  exit /b 1
)
set FLASK_HOST=127.0.0.1
set FLASK_PORT=5000
".venv\Scripts\python.exe" serve.py
pause
