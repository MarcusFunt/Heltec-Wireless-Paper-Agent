$ErrorActionPreference = 'Stop'
$ensureScript = Join-Path $PSScriptRoot 'ensure-paper-agent-services.ps1'
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
& $powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -File $ensureScript | Out-Null
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$composeFile = Join-Path $PSScriptRoot 'host\compose.yaml'
$hostDirectory = Join-Path $PSScriptRoot 'host'
& docker compose --ansi never -f $composeFile --project-directory $hostDirectory run --rm -T --no-deps mcp
exit $LASTEXITCODE
