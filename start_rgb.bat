@echo off
rem start_rgb.bat - double-click launcher: auto-elevate then run start_rgb.ps1
rem (logic lives in start_rgb.ps1; this bat only handles elevation + console)
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting Administrator privileges...
    powershell.exe -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b 0
)
echo Running start_rgb.ps1 ...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_rgb.ps1" %*
if %errorlevel% neq 0 pause
