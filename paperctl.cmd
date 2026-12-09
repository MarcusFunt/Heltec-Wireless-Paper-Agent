@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0ensure-paper-agent-services.ps1" >nul 2>&1
if errorlevel 1 exit /b %errorlevel%
docker compose --ansi never -f "%~dp0host\compose.yaml" --project-directory "%~dp0host" run --rm -T --no-deps cli %*
exit /b %errorlevel%
