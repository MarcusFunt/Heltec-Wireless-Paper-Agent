[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repoRoot = $PSScriptRoot
$hostDir = Join-Path $repoRoot 'host'
$composeFile = Join-Path $hostDir 'compose.yaml'
$port = 18769

if ($env:PAPER_STUDIO_PORT -match '^\d{1,5}$') {
    $port = [int]$env:PAPER_STUDIO_PORT
} else {
    $envFile = Join-Path $hostDir '.env'
    if (Test-Path -LiteralPath $envFile) {
        foreach ($line in Get-Content -LiteralPath $envFile) {
            if ($line -match '^\s*PAPER_STUDIO_PORT=(\d{1,5})\s*$') {
                $port = [int]$Matches[1]
                break
            }
        }
    }
}
if ($port -lt 1 -or $port -gt 65535) { throw 'PAPER_STUDIO_PORT must be between 1 and 65535.' }

function Show-PaperStudioNotice([string]$title, [string]$message) {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        $form = New-Object System.Windows.Forms.Form
        $form.Text = $title
        $form.StartPosition = 'CenterScreen'
        $form.FormBorderStyle = 'FixedDialog'
        $form.MaximizeBox = $false
        $form.MinimizeBox = $false
        $form.ShowInTaskbar = $true
        $form.TopMost = $true
        $form.ClientSize = New-Object System.Drawing.Size(560, 160)
        $label = New-Object System.Windows.Forms.Label
        $label.Text = $message
        $label.Location = New-Object System.Drawing.Point(18, 18)
        $label.Size = New-Object System.Drawing.Size(524, 86)
        $label.AutoSize = $false
        $label.Font = New-Object System.Drawing.Font('Segoe UI', 10)
        $button = New-Object System.Windows.Forms.Button
        $button.Text = 'Close'
        $button.Location = New-Object System.Drawing.Point(450, 118)
        $button.Size = New-Object System.Drawing.Size(90, 28)
        $button.DialogResult = [System.Windows.Forms.DialogResult]::OK
        $form.Controls.Add($label)
        $form.Controls.Add($button)
        $form.AcceptButton = $button
        $form.CancelButton = $button
        [void]$form.ShowDialog()
        $form.Dispose()
    } catch {
        Write-Host "$title`n$message"
    }
}

function Get-PaperStudioHealth([int]$listenPort) {
    try {
        return Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$listenPort/__health" -TimeoutSec 2
    } catch {
        return $null
    }
}

function Test-PaperStudioPage([int]$listenPort) {
    try {
        $page = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$listenPort/" -TimeoutSec 2
        return $page.Content -match '(?i)E-Paper Display Studio|Paper Studio'
    } catch {
        return $false
    }
}

function Compare-PaperStudioVersions([string]$left, [string]$right, [string]$pythonPath) {
    $line = 'import sys; from paper_agent.firmware_contracts import compare_versions; print(compare_versions(sys.argv[1], sys.argv[2]))'
    $priorPath = $env:PYTHONPATH
    $env:PYTHONPATH = if ($priorPath) { "$hostDir;$priorPath" } else { $hostDir }
    try {
        $result = & $pythonPath -c $line $left $right 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        try { return [int]($result | Select-Object -Last 1) } catch { return $null }
    } finally {
        $env:PYTHONPATH = $priorPath
    }
}

function Get-RegisteredPaperStudios([string]$directory) {
    $instances = [System.Collections.Generic.List[object]]::new()
    if (-not (Test-Path -LiteralPath $directory -PathType Container)) { return @() }
    foreach ($path in Get-ChildItem -LiteralPath $directory -Filter 'studio-*.json' -File -ErrorAction SilentlyContinue) {
        try {
            $record = Get-Content -LiteralPath $path.FullName -Raw | ConvertFrom-Json
            $recordPort = 0
            if (-not [int]::TryParse([string]$record.port, [ref]$recordPort)) { continue }
            if ($recordPort -lt 1 -or $recordPort -gt 65535 -or [string]$record.instance_id -notmatch '^[0-9a-f]{32}$') { continue }
            $health = Get-PaperStudioHealth $recordPort
            if (-not $health -or $health.instance_id -ne $record.instance_id -or $health.ready -ne $true) { continue }
            $instances.Add([pscustomobject]@{ Port = $recordPort; Health = $health; Record = $record; Path = $path.FullName })
        } catch {
            continue
        }
    }
    return $instances.ToArray()
}

function Wait-PaperStudioPortRelease([int]$listenPort) {
    for ($attempt = 0; $attempt -lt 80; $attempt++) {
        if (-not (Get-PaperStudioHealth $listenPort)) { return $true }
        Start-Sleep -Milliseconds 100
    }
    return $false
}

function Request-PaperStudioShutdown($instance) {
    $key = [string]$instance.Record.shutdown_key
    if ($key.Length -lt 32) { return $false }
    try {
        $null = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$($instance.Port)/__internal/shutdown" `
            -TimeoutSec 2 -ContentType 'application/json' -Headers @{ 'X-Paper-Agent-Instance-Key' = $key } -Body '{}'
        return Wait-PaperStudioPortRelease $instance.Port
    } catch {
        return $false
    }
}

$pythonCommand = Get-Command -Name python -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $pythonCommand) { throw 'Python is required to identify the Paper Studio build.' }
$pythonPath = $pythonCommand.Source
$previousPythonPath = $env:PYTHONPATH
$env:PYTHONPATH = if ($previousPythonPath) { "$hostDir;$previousPythonPath" } else { $hostDir }
Push-Location -LiteralPath $hostDir
try {
    $buildOutput = & $pythonPath -m paper_agent.studio_instances 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'Could not identify the Paper Studio code version.' }
    $candidate = ($buildOutput | Select-Object -Last 1) | ConvertFrom-Json
} finally {
    Pop-Location
    $env:PYTHONPATH = $previousPythonPath
}

$registry = Join-Path $env:LOCALAPPDATA 'paper-agent\studio-instances'
$instances = @(Get-RegisteredPaperStudios $registry)
$targetHealth = Get-PaperStudioHealth $port
$targetIsStudio = ($targetHealth -and $targetHealth.service -eq 'paper-studio') -or (Test-PaperStudioPage $port)
if ($targetIsStudio -and -not (@($instances | Where-Object Port -eq $port).Count)) {
    if (-not $targetHealth -or -not $targetHealth.app_version -or -not $targetHealth.build_id) {
        Show-PaperStudioNotice 'Paper Studio version could not be checked' "Paper Studio is already running on port $port, but it does not report a code version. Close that older window and try again."
        exit 1
    }
    $instances += [pscustomobject]@{ Port = $port; Health = $targetHealth; Record = $null; Path = $null }
}
elseif (-not $targetIsStudio -and (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)) {
    Show-PaperStudioNotice 'Paper Studio could not start' "Port $port is already used by another local service. Choose another PAPER_STUDIO_PORT and try again."
    exit 1
}

$decisions = @()
foreach ($instance in $instances) {
    $versionOrder = Compare-PaperStudioVersions $candidate.app_version $instance.Health.app_version $pythonPath
    if ($null -eq $versionOrder) {
        $action = 'unknown'
    } elseif ($versionOrder -lt 0) {
        $action = 'newer-running'
    } elseif ($versionOrder -gt 0) {
        $action = 'replace'
    } elseif ($candidate.build_id -eq $instance.Health.build_id) {
        $action = 'duplicate'
    } else {
        try {
            $candidateTime = [long]$candidate.built_at_ns
            $existingTime = [long]$instance.Health.built_at_ns
            $action = if ($candidateTime -gt $existingTime) { 'replace' } else { 'newer-build-running' }
        } catch {
            $action = 'unknown'
        }
    }
    $decisions += [pscustomobject]@{ Instance = $instance; Action = $action }
}

$blocked = @($decisions | Where-Object { $_.Action -in @('newer-running', 'newer-build-running', 'unknown') })
if ($blocked.Count) {
    $item = $blocked[0].Instance
    $version = [string]$item.Health.app_version
    if ($blocked[0].Action -eq 'unknown') {
        $title = 'Paper Studio version could not be checked'
        $message = "A Paper Studio window is already running on port $($item.Port), but its version could not be compared safely. Close this message and use that window or update it first."
    } elseif ($blocked[0].Action -eq 'newer-running') {
        $title = 'Newer Paper Studio is already running'
        $message = "There is already a newer version of Paper Studio ($version) running on port $($item.Port). Close this message and use that window."
    } else {
        $title = 'Newer Paper Studio code is already running'
        $message = "A newer Paper Studio build (version $version) is already running on port $($item.Port). Close this message and use that window."
    }
    Show-PaperStudioNotice $title $message
    exit 1
}

foreach ($decision in @($decisions | Where-Object Action -eq 'replace')) {
    $instance = $decision.Instance
    if ($instance.Record) {
        if (-not (Request-PaperStudioShutdown $instance)) {
            Show-PaperStudioNotice 'Paper Studio update could not start' "The older Paper Studio instance on port $($instance.Port) could not be closed safely. Close that instance and try again."
            exit 1
        }
    } elseif ($instance.Port -ne $port) {
        Show-PaperStudioNotice 'Paper Studio update could not start' "An older Paper Studio instance is running on port $($instance.Port), but it is not registered for safe shutdown. Close that instance and try again."
        exit 1
    }
}

$duplicate = @($decisions | Where-Object Action -eq 'duplicate')
if ($duplicate.Count) {
    $item = $duplicate[0].Instance
    Show-PaperStudioNotice 'Paper Studio is already open' "Another window is already running the latest code (version $($item.Health.app_version), build $($item.Health.build_id)) on port $($item.Port). Close this message and use that window."
    exit 0
}

try {
    Write-Host 'Starting local Paper Agent services...'
    & (Join-Path $repoRoot 'ensure-paper-agent-services.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Could not start the Paper Agent Vault, firmware Broker, or board relay.' }
    Write-Host "Building Paper Studio $($candidate.app_version) and starting it on port $port..."
    Push-Location -LiteralPath $hostDir
    try {
        docker compose --ansi never --project-directory $hostDir -f $composeFile build --quiet studio
        if ($LASTEXITCODE -ne 0) { throw 'Docker could not build the current Paper Studio code.' }
        docker compose --ansi never --project-directory $hostDir -f $composeFile up -d --no-deps studio
        if ($LASTEXITCODE -ne 0) { throw "Docker could not replace the Paper Studio instance on port $port." }
    } finally {
        Pop-Location
    }
    $ready = $null
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        $ready = Get-PaperStudioHealth $port
        if ($ready -and $ready.app_version -eq $candidate.app_version -and $ready.build_id -eq $candidate.build_id) { break }
        Start-Sleep -Seconds 1
    }
    if (-not $ready -or $ready.app_version -ne $candidate.app_version -or $ready.build_id -ne $candidate.build_id) {
        throw "Paper Studio did not become ready with the current code on port $port. Check Docker logs with docker compose logs studio."
    }
    Write-Host "Paper Studio $($ready.app_version) is ready on port $port."
    Start-Process "http://127.0.0.1:$port/"
} catch {
    Show-PaperStudioNotice 'Paper Studio could not start' $_.Exception.Message
    exit 1
}
