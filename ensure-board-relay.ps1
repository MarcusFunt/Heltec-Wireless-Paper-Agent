[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$installRoot = $PSScriptRoot
$envFile = Join-Path $installRoot 'host\.env'
if (-not (Test-Path $envFile)) {
    throw 'Host configuration is missing. Run install.ps1 first.'
}

$settings = @{}
foreach ($line in Get-Content -Path $envFile) {
    if ($line -match '^\s*([A-Za-z0-9_]+)=(.*)$') { $settings[$Matches[1]] = $Matches[2].Trim() }
}
$port = 19001
if ($settings.ContainsKey('PAPER_AGENT_PROXY_PORT')) { $port = [int]$settings['PAPER_AGENT_PROXY_PORT'] }
$boardUrl = ''
if ($settings.ContainsKey('PAPER_BOARD_URL')) { $boardUrl = $settings['PAPER_BOARD_URL'] }
$pidFile = Join-Path $installRoot 'host\board-relay.pid'
$healthUrl = "http://127.0.0.1:$port/__health"
$expectedIdentity = "heltec-paper-relay/1|$boardUrl"

function Get-RelayIdentity {
    try {
        $result = Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 -Uri $healthUrl
        if ($result.StatusCode -eq 200) { return [string]$result.Content }
    }
    catch { }
    return $null
}

$identity = Get-RelayIdentity
if ($identity -eq $expectedIdentity) { exit 0 }
if ($identity -and $identity.StartsWith('heltec-paper-relay/1|')) {
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Method Post -Uri "http://127.0.0.1:$port/__stop" | Out-Null } catch { }
    Start-Sleep -Milliseconds 250
}
elseif (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
    throw "The local relay port $port is already in use by another program. Change PAPER_AGENT_PROXY_PORT in host\.env and retry."
}

$serverScript = Join-Path $installRoot 'board-relay.ps1'
$stdoutLog = Join-Path $installRoot 'host\board-relay.stdout.log'
$stderrLog = Join-Path $installRoot 'host\board-relay.stderr.log'
$argumentLine = '-NoLogo -NoProfile -ExecutionPolicy Bypass -File "{0}" -RunServer -Port {1} -BoardUrl "{2}" -PidFile "{3}"' -f $serverScript, $port, $boardUrl, $pidFile
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$process = Start-Process -FilePath $powershell -ArgumentList $argumentLine -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog

for ($attempt = 0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Milliseconds 300
    $identity = Get-RelayIdentity
    if ($identity -eq $expectedIdentity) { exit 0 }
    if ($process.HasExited) { break }
}
if (-not $process.HasExited) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
throw "The loopback-only board relay did not start on 127.0.0.1:$port. See host\board-relay.stderr.log."
