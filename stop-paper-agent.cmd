@echo off
setlocal
docker compose --ansi never -f "%~dp0host\compose.yaml" --project-directory "%~dp0host" stop studio
set "result=%ERRORLEVEL%"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop-board-relay.ps1" >nul 2>&1
exit /b %result%
