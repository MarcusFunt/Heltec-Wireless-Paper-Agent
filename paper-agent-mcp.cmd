@echo off
setlocal
rem Use the PowerShell launcher so the loopback board relay is started first.
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0paper-agent-mcp.ps1"
exit /b %errorlevel%
