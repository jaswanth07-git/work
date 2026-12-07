@echo off
setlocal
cd /d "%~dp0"

echo Checking if BikeFlow server is already running on port 8000...
powershell -NoProfile -Command "$c = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue; if ($c) { Write-Host 'BikeFlow already running on port 8000 (PID:' $c.OwningProcess ')'; exit 1 } else { exit 0 }"
if errorlevel 1 (
    echo Opening already running portals...
    start "" "http://127.0.0.1:8000/portal/dashboard.html"
    start "" "http://127.0.0.1:8000/portal/customer.html"
    exit /b 0
)

echo Starting BikeFlow FastAPI + MySQL 8.0 Server on http://127.0.0.1:8000 ...
set "PY_EXE=C:\Users\jaswa\AppData\Local\Python\bin\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

powershell -NoProfile -Command "$p = Start-Process -FilePath '%PY_EXE%' -ArgumentList '-m','uvicorn','app.main:app','--host','0.0.0.0','--port','8000' -WorkingDirectory '%CD%' -WindowStyle Minimized -PassThru; Set-Content -Path '%CD%\bikeflow.pid' -Value $p.Id"

timeout /t 3 /nobreak > nul
start "" "http://127.0.0.1:8000/portal/dashboard.html"
start "" "http://127.0.0.1:8000/portal/customer.html"
echo BikeFlow started cleanly.
