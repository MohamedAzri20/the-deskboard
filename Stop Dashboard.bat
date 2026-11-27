@echo off
cd /d "%~dp0"
rem Finds whatever is listening on port 8765 and stops it - only if it is Python (The DeskBoard).
powershell -NoProfile -ExecutionPolicy Bypass -Command "$c = Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; if (-not $c) { Write-Host 'The DeskBoard is not running.'; exit 0 }; $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue; if ($p -and $p.ProcessName -like 'python*') { Stop-Process -Id $p.Id -Force; Write-Host 'The DeskBoard stopped.' } else { Write-Host ('Port 8765 is used by another program (' + $p.ProcessName + '). Nothing was stopped.') }"
rem also stop the adb background helper, so its folder can be moved or updated
taskkill /F /IM adb.exe >nul 2>&1
del dashboard.pid >nul 2>&1
timeout /t 3 >nul
