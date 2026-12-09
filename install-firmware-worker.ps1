[CmdletBinding()]
param([switch]$Force)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$repoRoot = $PSScriptRoot
$hostDirectory = Join-Path $repoRoot 'host'
$envFile = Join-Path $hostDirectory '.env'
$settings = @{}
if (Test-Path -LiteralPath $envFile) {
    foreach ($line in Get-Content -LiteralPath $envFile) {
        if ($line -match '^\s*([A-Za-z0-9_]+)=(.*)$') { $settings[$Matches[1]] = $Matches[2].Trim() }
    }
}
$firmwareHome = if ($settings.ContainsKey('PAPER_AGENT_FIRMWARE_HOME')) {
    $settings['PAPER_AGENT_FIRMWARE_HOME']
} elseif (Test-Path 'D:\') {
    'D:\Heltec Paper Agent\firmware'
} else {
    Join-Path $env:LOCALAPPDATA 'Heltec Paper Agent\firmware'
}
$firmwareHome = [IO.Path]::GetFullPath($firmwareHome)
$workerVenv = Join-Path $firmwareHome 'worker-venv'
$workerPython = Join-Path $workerVenv 'Scripts\python.exe'
$toolTemp = Join-Path $firmwareHome 'tmp'
New-Item -ItemType Directory -Force -Path $firmwareHome, (Join-Path $firmwareHome 'artifacts'), (Join-Path $firmwareHome 'build-cache'), $toolTemp | Out-Null
$env:TEMP = $toolTemp
$env:TMP = $toolTemp
$env:TMPDIR = $toolTemp

if ($Force -or -not (Test-Path -LiteralPath $workerPython -PathType Leaf)) {
    $pythonLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pythonLauncher) {
        & $pythonLauncher.Source -3.11 -m venv $workerVenv
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the isolated firmware worker Python environment.' }
    } else {
        $python = Get-Command python.exe -ErrorAction SilentlyContinue
        if (-not $python) { throw 'Python 3.11 is required for firmware build and USB workers. Install Python 3.11, then rerun Install.cmd.' }
        & $python.Source -m venv $workerVenv
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the isolated firmware worker Python environment.' }
    }
    & $workerPython -m pip install --disable-pip-version-check --no-cache-dir --requirement (Join-Path $hostDirectory 'requirements-firmware-worker.lock')
    if ($LASTEXITCODE -ne 0) { throw 'Could not install pinned firmware worker dependencies.' }
}

$revision = $null
$git = Get-Command git.exe -ErrorAction SilentlyContinue
if ($git) {
    $revision = (& $git.Source -C $repoRoot rev-parse --verify HEAD 2>$null | Out-String).Trim().ToLowerInvariant()
    if ($LASTEXITCODE -ne 0 -or $revision -notmatch '^[0-9a-f]{40,64}$') { $revision = $null }
}
if (-not $revision) {
    $inventory = [System.Collections.Generic.List[string]]::new()
    $firmwarePath = Join-Path $repoRoot 'firmware'
    foreach ($file in Get-ChildItem -LiteralPath $firmwarePath -File -Recurse | Where-Object { $_.FullName -notmatch '[\\/](\.pio|\.git|__pycache__|\.pytest_cache)[\\/]' } | Sort-Object FullName) {
        $relative = $file.FullName.Substring($firmwarePath.Length).TrimStart('\').Replace('\', '/')
        $hash = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $inventory.Add("$relative $hash")
    }
    $joined = [Text.Encoding]::UTF8.GetBytes(($inventory -join "`n"))
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $revision = ([BitConverter]::ToString($sha.ComputeHash($joined))).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
}

$envLines = [System.Collections.Generic.List[string]]::new()
$existingEnv = if (Test-Path -LiteralPath $envFile) { Get-Content -LiteralPath $envFile } else { @() }
foreach ($line in $existingEnv) {
    if ($line -match '^PAPER_(AGENT_FIRMWARE_HOME|AGENT_ARTIFACT_DIR|AGENT_SOURCE_REVISION|AGENT_JOB_BROKER_PORT|AGENT_VAULT_PORT)=') { continue }
    $envLines.Add([string]$line)
}
$normalizedHome = $firmwareHome.Replace('\', '/')
$envLines.Add("PAPER_AGENT_FIRMWARE_HOME=$normalizedHome")
$envLines.Add("PAPER_AGENT_SOURCE_REVISION=$revision")
$envLines.Add('PAPER_AGENT_JOB_BROKER_PORT=19003')
$envLines.Add('PAPER_AGENT_VAULT_PORT=19002')
Set-Content -LiteralPath $envFile -Value $envLines.ToArray() -Encoding ascii
Write-Host "Pinned firmware workers are ready. Build cache and artifacts are stored at $firmwareHome."
