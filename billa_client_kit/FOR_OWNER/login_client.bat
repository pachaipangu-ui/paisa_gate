@echo off
if "%~1"=="" (
  echo Usage: login_client.bat USERNAME
  pause
  exit /b
)
python billa_autotrader.py --login %1
pause
