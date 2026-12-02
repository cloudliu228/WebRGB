@echo off
rem uninstall_webrgb.bat - double-click launcher: auto-elevate then run uninstall_webrgb.ps1
rem Preview first:  uninstall_webrgb.bat -DryRun
rem Full uninstall: uninstall_webrgb.bat
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting Administrator privileges...
    powershell.exe -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    exit /b 0
)
echo Running uninstall_webrgb.ps1 ...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall_webrgb.ps1" %*
pause
