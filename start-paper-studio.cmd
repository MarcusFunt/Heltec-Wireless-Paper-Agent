@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0ensure-board-relay.ps1"
if errorlevel 1 exit /b %errorlevel%
docker compose --ansi never -f "%~dp0host\compose.yaml" --project-directory "%~dp0host" up -d studio
if errorlevel 1 exit /b %errorlevel%
set "PAPER_STUDIO_PORT=8765"
if exist "%~dp0host\.env" for /f "tokens=1,2 delims==" %%A in ('findstr /b "PAPER_STUDIO_PORT=" "%~dp0host\.env"') do set "PAPER_STUDIO_PORT=%%B"
start "" "http://127.0.0.1:%PAPER_STUDIO_PORT%/"
