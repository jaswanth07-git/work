@echo off
setlocal
cd /d "%~dp0"

echo Stopping BikeFlow server...
powershell -NoProfile -Command "
  if (Test-Path 'bikeflow.pid') {
    $pidVal = Get-Content 'bikeflow.pid' | Select-Object -First 1;
    if ($pidVal) { Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue }
    Remove-Item 'bikeflow.pid' -Force -ErrorAction SilentlyContinue;
  }
  $conns = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue;
  foreach ($c in $conns) {
    Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue;
  }
  Write-Host 'BikeFlow stopped cleanly.';
"
