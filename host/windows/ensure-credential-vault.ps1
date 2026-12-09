[CmdletBinding()]
param([int]$Port = 19002)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ([string]::IsNullOrWhiteSpace($env:APPDATA)) { throw 'The interactive Windows user profile is unavailable.' }
$root = Join-Path $env:APPDATA 'Heltec Paper Agent'
$capability = Join-Path $root 'vault.capability'
$installRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$serverScript = Join-Path $PSScriptRoot 'credential-vault.ps1'
$logs = Join-Path $installRoot 'host'
$stdoutLog = Join-Path $logs 'credential-vault.stdout.log'
$stderrLog = Join-Path $logs 'credential-vault.stderr.log'
New-Item -ItemType Directory -Force -Path $root, $logs | Out-Null

function Test-VaultReady {
    if (-not (Test-Path -LiteralPath $capability -PathType Leaf)) { return $false }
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
        return $response.ready -eq $true -and $response.protection -eq 'dpapi-current-user'
    }
    catch { return $false }
}

if (Test-VaultReady) { exit 0 }
if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
    throw "Port $Port is occupied by a service that is not the Heltec credential Vault."
}
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$arguments = '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -Port {1}' -f $serverScript, $Port
$process = Start-Process -FilePath $powershell -ArgumentList $arguments -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog
for ($attempt = 0; $attempt -lt 50; $attempt++) {
    Start-Sleep -Milliseconds 250
    if (Test-VaultReady) { exit 0 }
    if ($process.HasExited) { break }
}
if (-not $process.HasExited) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
throw 'The DPAPI credential Vault did not start. Check host\credential-vault.stderr.log.'
