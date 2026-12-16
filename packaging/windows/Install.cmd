@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_windows.ps1"
if errorlevel 1 (
  echo Installation failed. Please read the error above.
  pause
  exit /b 1
)
