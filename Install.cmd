@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -InstallDocker %*
set "result=%ERRORLEVEL%"
if not "%result%"=="0" echo Installation failed with exit code %result%.
pause
exit /b %result%
