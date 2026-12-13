@echo off
rem download_deps.bat - Download/update latest OpenRGB Windows 64-bit and LibreHardwareMonitor runtime files
echo Running download_deps.ps1 ...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0download_deps.ps1" %*
pause
