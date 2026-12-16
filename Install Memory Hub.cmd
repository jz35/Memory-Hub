@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\build_windows.ps1" -Install
if errorlevel 1 (
  echo Build or installation failed. Please read the error above.
  pause
  exit /b 1
)
