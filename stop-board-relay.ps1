[CmdletBinding()]
param()

$settings = @{}
$envFile = Join-Path $PSScriptRoot 'host\.env'
if (Test-Path $envFile) {
    foreach ($line in Get-Content -Path $envFile) {
        if ($line -match '^\s*([A-Za-z0-9_]+)=(.*)$') { $settings[$Matches[1]] = $Matches[2].Trim() }
    }
}
$port = 19001
if ($settings.ContainsKey('PAPER_AGENT_PROXY_PORT')) { $port = [int]$settings['PAPER_AGENT_PROXY_PORT'] }
try {
    $result = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Method Post -Uri "http://127.0.0.1:$port/__stop"
    if ($result.StatusCode -eq 200) { Write-Host 'Board relay stopped.' }
}
catch { }
