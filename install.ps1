[CmdletBinding()]
param(
    [string]$InstallDirectory = (Join-Path $env:LOCALAPPDATA 'Programs\Heltec Paper Agent'),
    [string]$BoardUrl,
    [switch]$InstallDocker,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$sourceRoot = [IO.Path]::GetFullPath($PSScriptRoot)
if (-not (Test-Path (Join-Path $sourceRoot 'host\compose.yaml'))) {
    throw 'This installer must be run from the extracted Heltec Wireless Paper Agent folder.'
}
$installRoot = [IO.Path]::GetFullPath($InstallDirectory)

if (-not [StringComparer]::OrdinalIgnoreCase.Equals($sourceRoot.TrimEnd('\'), $installRoot.TrimEnd('\'))) {
    New-Item -ItemType Directory -Force -Path $installRoot | Out-Null
    $excluded = @('.git', '.venv', '.pio', '.local', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', 'paper-agent-data', 'dist', 'build')
    & robocopy $sourceRoot $installRoot /E /NFL /NDL /NJH /NJS /NP /XD $excluded /XF '*.pyc' '*.log' '*.pid' '.env' '.env.*' 'mcp-server-config.json' '*.bin' '*.elf' '*.map'
    if ($LASTEXITCODE -ge 8) {
        throw "Could not copy the application files (robocopy exit code $LASTEXITCODE)."
    }
}

$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker -and $InstallDocker) {
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) {
        throw 'Docker is not installed and winget is unavailable. Install Docker Desktop, then rerun this script.'
    }
    & winget install --exact --id Docker.DockerDesktop --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Desktop installation failed (winget exit code $LASTEXITCODE)."
    }
    $docker = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $docker) {
        $dockerDirectory = Join-Path $env:ProgramFiles 'Docker\Docker\resources\bin'
        if (Test-Path (Join-Path $dockerDirectory 'docker.exe')) {
            $env:PATH = "$dockerDirectory;$env:PATH"
            $docker = Get-Command docker -ErrorAction SilentlyContinue
        }
    }
}
if (-not $docker) {
    throw 'Docker Desktop is required. Install it first or rerun this script with -InstallDocker.'
}

function Get-DockerEngineVersion {
    $version = & docker info --format '{{.ServerVersion}}' 2>$null
    if ($LASTEXITCODE -eq 0 -and $version) {
        return ($version | Out-String).Trim()
    }
    return $null
}

$engine = Get-DockerEngineVersion
if (-not $engine) {
    $desktopCandidates = @(
        (Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Docker\Docker\Docker Desktop.exe')
    )
    $desktop = $desktopCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($desktop) {
        Write-Host 'Starting Docker Desktop and waiting for its engine...'
        Start-Process -FilePath $desktop
    }
    $deadline = (Get-Date).AddSeconds(180)
    while ((Get-Date) -lt $deadline) {
        $engine = Get-DockerEngineVersion
        if ($engine) { break }
        Start-Sleep -Seconds 2
    }
}
if (-not $engine) {
    throw 'The Docker engine is not responding. Start Docker Desktop and rerun this installer.'
}
$composeVersion = & docker compose version --short 2>$null
if ($LASTEXITCODE -ne 0 -or -not $composeVersion) {
    throw 'Docker Compose is required. Update Docker Desktop and rerun this installer.'
}
$dockerSettingsPath = Join-Path $env:APPDATA 'Docker\settings-store.json'
if (-not (Test-Path $dockerSettingsPath)) {
    throw "Could not verify Docker Desktop host networking because its settings file is missing at $dockerSettingsPath. Open Docker Desktop, enable host networking in Settings > Resources > Network, then rerun Install.cmd."
}
try { $dockerSettings = Get-Content -Raw -Path $dockerSettingsPath | ConvertFrom-Json }
catch { throw "Could not read Docker Desktop settings at $dockerSettingsPath." }
if ($dockerSettings.HostNetworkingEnabled -ne $true) {
    throw 'Enable Docker Desktop host networking in Settings > Resources > Network, then rerun Install.cmd. Paper Studio uses loopback-only host networking to reach the board safely.'
}

$hostDirectory = Join-Path $installRoot 'host'
$envFile = Join-Path $hostDirectory '.env'
$originalEnvLines = if (Test-Path $envFile) { @(Get-Content -Path $envFile) } else { @() }
$portMatch = $originalEnvLines | Where-Object { $_ -match '^PAPER_STUDIO_PORT=(\d{2,5})$' } | Select-Object -First 1
if ($portMatch) {
    $null = $portMatch -match '^PAPER_STUDIO_PORT=(\d{2,5})$'
    $studioPort = [int]$Matches[1]
}
else {
    $studioPort = 8765
    while (Get-NetTCPConnection -State Listen -LocalPort $studioPort -ErrorAction SilentlyContinue) {
        $studioPort++
        if ($studioPort -gt 8785) { throw 'No free local port found between 8765 and 8785.' }
    }
}

$proxyLine = $originalEnvLines | Where-Object { $_ -match '^PAPER_AGENT_PROXY_PORT=(\d{2,5})$' } | Select-Object -First 1
if ($proxyLine) {
    $null = $proxyLine -match '^PAPER_AGENT_PROXY_PORT=(\d{2,5})$'
    $proxyPort = [int]$Matches[1]
}
else {
    $proxyPort = 19000
    while (Get-NetTCPConnection -State Listen -LocalPort $proxyPort -ErrorAction SilentlyContinue) {
        $proxyPort++
        if ($proxyPort -gt 19100) { throw 'No free loopback relay port found between 19000 and 19100.' }
    }
}
$boardLine = $originalEnvLines | Where-Object { $_ -match '^PAPER_BOARD_URL=https?://[^/]+/?$' } | Select-Object -First 1
$envLines = [System.Collections.Generic.List[string]]::new()
foreach ($line in $originalEnvLines) {
    if ($line -match '^PAPER_(STUDIO_PORT|AGENT_PROXY_PORT|BOARD_URL)=') { continue }
    $envLines.Add([string]$line)
}
$envLines.Add("PAPER_STUDIO_PORT=$studioPort")
$envLines.Add("PAPER_AGENT_PROXY_PORT=$proxyPort")
if ($boardLine) { $envLines.Add($boardLine) } else { $envLines.Add('PAPER_BOARD_URL=') }
Set-Content -Path $envFile -Value $envLines.ToArray() -Encoding ascii

Write-Host "Using Docker Engine $engine and Compose $composeVersion."
Write-Host "Building and starting Paper Studio on localhost:$studioPort ..."
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
& $powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $installRoot 'ensure-board-relay.ps1')
if ($LASTEXITCODE -ne 0) { throw 'Could not start the local board relay.' }
Push-Location $hostDirectory
try {
    & docker compose --ansi never up -d --build studio
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Compose could not build or start Paper Studio (exit code $LASTEXITCODE)."
    }
}
finally {
    Pop-Location
}

$studioUrl = "http://127.0.0.1:$studioPort/"
$ready = $false
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri ($studioUrl + 'api/studio/revision') -TimeoutSec 2
        if ($response.StatusCode -eq 200) { $ready = $true; break }
    }
    catch {
        Start-Sleep -Seconds 2
    }
}
if (-not $ready) {
    throw "The container started, but Paper Studio did not answer at $studioUrl."
}

$mcpScript = Join-Path $installRoot 'paper-agent-mcp.ps1'
$mcpArgs = @('-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $mcpScript)
$mcpConfig = @{ mcpServers = @{ 'heltec-paper' = @{ command = $powershell; args = $mcpArgs } } } | ConvertTo-Json -Depth 5
$mcpConfigPath = Join-Path $installRoot 'mcp-server-config.json'
[System.IO.File]::WriteAllText($mcpConfigPath, $mcpConfig + [Environment]::NewLine, [System.Text.UTF8Encoding]::new($false))

$programs = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Heltec Paper Agent'
New-Item -ItemType Directory -Force -Path $programs | Out-Null
$shell = New-Object -ComObject WScript.Shell
foreach ($shortcutInfo in @(
    @{ Name = 'Paper Studio.lnk'; Target = (Join-Path $installRoot 'start-paper-studio.cmd') },
    @{ Name = 'Stop Paper Agent.lnk'; Target = (Join-Path $installRoot 'stop-paper-agent.cmd') }
)) {
    $shortcut = $shell.CreateShortcut((Join-Path $programs $shortcutInfo.Name))
    $shortcut.TargetPath = $shortcutInfo.Target
    $shortcut.WorkingDirectory = $installRoot
    $shortcut.Save()
}

Write-Host "Paper Studio is ready at $studioUrl"
Write-Host "Persistent application state is stored in the Docker volume 'heltec-wireless-paper-agent-data'."
Write-Host "MCP client config example: $(Join-Path $installRoot 'mcp-server-config.json')"
Write-Host "The board relay listens only on 127.0.0.1:$proxyPort. Docker Desktop host networking must stay enabled."
Write-Host "For CLI commands, use $(Join-Path $installRoot 'paperctl.cmd'). To set up the board, run configure-board.ps1 -Url http://BOARD-IP."
if (-not $NoBrowser) {
    Start-Process $studioUrl
}
if ($BoardUrl) {
    & (Join-Path $installRoot 'configure-board.ps1') -Url $BoardUrl
}
