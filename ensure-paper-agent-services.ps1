[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repoRoot = $PSScriptRoot
$studioInstances = Join-Path $env:LOCALAPPDATA 'paper-agent\studio-instances'
New-Item -ItemType Directory -Force -Path $studioInstances | Out-Null
$settings = @{}
$envFile = Join-Path $repoRoot 'host\.env'
if (Test-Path -LiteralPath $envFile) {
    foreach ($line in Get-Content -LiteralPath $envFile) {
        if ($line -match '^\s*([A-Za-z0-9_]+)=(.*)$') { $settings[$Matches[1]] = $Matches[2].Trim() }
    }
}
$vaultPort = if ($settings.ContainsKey('PAPER_AGENT_VAULT_PORT')) { [int]$settings['PAPER_AGENT_VAULT_PORT'] } else { 19002 }
$brokerPort = if ($settings.ContainsKey('PAPER_AGENT_JOB_BROKER_PORT')) { [int]$settings['PAPER_AGENT_JOB_BROKER_PORT'] } else { 19003 }
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
& $powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $repoRoot 'host\windows\ensure-credential-vault.ps1') -Port $vaultPort
if ($LASTEXITCODE -ne 0) { throw 'Could not start the DPAPI credential Vault.' }
& $powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $repoRoot 'host\windows\ensure-firmware-job-broker.ps1') -Port $brokerPort
if ($LASTEXITCODE -ne 0) { throw 'Could not start the firmware job Broker.' }
& $powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $repoRoot 'ensure-board-relay.ps1')
if ($LASTEXITCODE -ne 0) { throw 'Could not start the loopback board relay.' }
