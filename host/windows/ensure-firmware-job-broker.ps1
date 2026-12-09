[CmdletBinding()]
param([int]$Port = 19003)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ([string]::IsNullOrWhiteSpace($env:APPDATA)) { throw 'The interactive Windows user profile is unavailable.' }
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$root = Join-Path $env:APPDATA 'Heltec Paper Agent'
$capability = Join-Path $root 'job-broker.capability'
$stateDirectory = Join-Path $root 'firmware-jobs'
$envFile = Join-Path $repoRoot 'host\.env'
$settings = @{}
if (Test-Path -LiteralPath $envFile) {
    foreach ($line in Get-Content -LiteralPath $envFile) {
        if ($line -match '^\s*([A-Za-z0-9_]+)=(.*)$') { $settings[$Matches[1]] = $Matches[2].Trim() }
    }
}
if ($settings.ContainsKey('PAPER_AGENT_JOB_BROKER_PORT')) { $Port = [int]$settings['PAPER_AGENT_JOB_BROKER_PORT'] }
$firmwareHome = if ($settings.ContainsKey('PAPER_AGENT_FIRMWARE_HOME')) { $settings['PAPER_AGENT_FIRMWARE_HOME'] } elseif (Test-Path 'D:\') { 'D:\Heltec Paper Agent\firmware' } else { Join-Path $env:LOCALAPPDATA 'Heltec Paper Agent\firmware' }
$workerPython = if ($settings.ContainsKey('PAPER_AGENT_WORKER_PYTHON')) { $settings['PAPER_AGENT_WORKER_PYTHON'] } else { Join-Path $firmwareHome 'worker-venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $workerPython -PathType Leaf)) { throw 'The isolated firmware tools are missing. Run Install.cmd to install them.' }
$stdoutLog = Join-Path $repoRoot 'host\firmware-job-broker.stdout.log'
$stderrLog = Join-Path $repoRoot 'host\firmware-job-broker.stderr.log'
New-Item -ItemType Directory -Force -Path $root, $stateDirectory, $firmwareHome, (Split-Path -Parent $stdoutLog) | Out-Null

function Set-PrivateAcl([string]$Path) {
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    & icacls.exe $Path /inheritance:r /grant:r "*${sid}:F" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Could not restrict the firmware Broker capability file.' }
}

if (-not (Test-Path -LiteralPath $capability -PathType Leaf)) {
    $key = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($key) } finally { $rng.Dispose() }
    $encoded = [Convert]::ToBase64String($key).TrimEnd('=').Replace('+', '-').Replace('/', '_')
    [IO.File]::WriteAllText($capability, $encoded, [Text.Encoding]::ASCII)
    Set-PrivateAcl $capability
}

function Test-BrokerReady {
    try {
        $encoded = (Get-Content -LiteralPath $capability -Raw -Encoding ASCII).Trim()
        $base64 = $encoded.Replace('-', '+').Replace('_', '/')
        while (($base64.Length % 4) -ne 0) { $base64 += '=' }
        $key = [Convert]::FromBase64String($base64)
        if ($key.Length -lt 32) { return $false }
        $timestamp = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds().ToString()
        $nonceBytes = New-Object byte[] 18
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
        try { $rng.GetBytes($nonceBytes) }
        finally { $rng.Dispose() }
        $nonce = [Convert]::ToBase64String($nonceBytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
        $emptyDigest = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
        $canonical = "GET`n/v1/health`n$timestamp`n$nonce`n$emptyDigest"
        $hmac = New-Object Security.Cryptography.HMACSHA256(,$key)
        try { $signature = ([BitConverter]::ToString($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($canonical)))).Replace('-', '').ToLowerInvariant() }
        finally { $hmac.Dispose() }
        $headers = @{ 'X-Paper-Timestamp' = $timestamp; 'X-Paper-Nonce' = $nonce; 'X-Paper-Signature' = $signature }
        $response = Invoke-RestMethod -UseBasicParsing -TimeoutSec 2 -Uri "http://127.0.0.1:$Port/v1/health" -Headers $headers
        return $response.ready -eq $true -and $response.service -eq 'firmware-job-broker/1'
    }
    catch { return $false }
}

if (Test-BrokerReady) { exit 0 }
if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
    throw "Port $Port is occupied by a service that is not the Heltec firmware Broker."
}
$env:PAPER_AGENT_JOB_BROKER_PORT = [string]$Port
$env:PAPER_AGENT_JOB_BROKER_CAPABILITY_FILE = $capability
$env:PAPER_AGENT_JOB_STATE_DIR = $stateDirectory
$env:PAPER_AGENT_REPO_ROOT = $repoRoot
$env:PAPER_AGENT_FIRMWARE_HOME = $firmwareHome
$env:PAPER_AGENT_ARTIFACT_DIR = Join-Path $firmwareHome 'artifacts'
$env:PAPER_AGENT_SOURCE_REVISION = if ($settings.ContainsKey('PAPER_AGENT_SOURCE_REVISION')) { $settings['PAPER_AGENT_SOURCE_REVISION'] } else { '' }
$env:PAPER_AGENT_WORKER_PYTHON = $workerPython
$env:PAPER_AGENT_PLATFORMIO_PYTHON = $workerPython
$env:PAPER_AGENT_VAULT_URL = if ($settings.ContainsKey('PAPER_AGENT_VAULT_PORT')) { "http://127.0.0.1:$($settings['PAPER_AGENT_VAULT_PORT'])" } else { 'http://127.0.0.1:19002' }
$env:PAPER_AGENT_VAULT_CAPABILITY_FILE = Join-Path $root 'vault.capability'
$env:PYTHONPATH = (Join-Path $repoRoot 'host') + ';' + $env:PYTHONPATH
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$argumentLine = '-m paper_agent.firmware_broker --host 127.0.0.1 --port {0}' -f $Port
$process = Start-Process -FilePath $workerPython -ArgumentList $argumentLine -WorkingDirectory $repoRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    Start-Sleep -Milliseconds 250
    if (Test-BrokerReady) { exit 0 }
    if ($process.HasExited) { break }
}
if (-not $process.HasExited) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
throw 'The firmware job Broker did not start on loopback. Check host\firmware-job-broker.stderr.log.'
