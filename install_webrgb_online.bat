@echo off
rem install_webrgb_online.bat - double-click launcher: auto-elevate then run install_webrgb_online.ps1
rem (logic lives in install_webrgb_online.ps1; this bat only handles elevation + console)
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting Administrator privileges...
    powershell.exe -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b 0
)
echo Running install_webrgb_online.ps1 ...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_webrgb_online.ps1" %*
pause
