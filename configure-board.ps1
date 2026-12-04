[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Url
)

$ErrorActionPreference = 'Stop'
if ($Url -notmatch '^https?://[^/]+/?$') {
    throw 'Board URL must contain only a scheme and host, for example http://192.168.1.50.'
}

$envFile = Join-Path $PSScriptRoot 'host\.env'
$lines = [System.Collections.Generic.List[string]]::new()
if (Test-Path $envFile) {
    foreach ($line in Get-Content -Path $envFile) {
        if ($line -match '^PAPER_BOARD_URL=') { continue }
        $lines.Add([string]$line)
    }
}
$lines.Add("PAPER_BOARD_URL=$($Url.TrimEnd('/'))")
Set-Content -Path $envFile -Value $lines.ToArray() -Encoding ascii

$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
& $powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'ensure-board-relay.ps1')
if ($LASTEXITCODE -ne 0) { throw 'Could not start the local board relay.' }

$composeFile = Join-Path $PSScriptRoot 'host\compose.yaml'
$projectDirectory = Join-Path $PSScriptRoot 'host'
$secureToken = Read-Host 'Board API token from USB serial (input is hidden)' -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
try {
    $env:PAPER_AGENT_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    & docker compose --ansi never -f $composeFile --project-directory $projectDirectory run --rm -T -e PAPER_AGENT_TOKEN cli init --url $Url
    $result = $LASTEXITCODE
    if ($result -ne 0) {
        throw "Board configuration did not verify (exit code $result). The token and URL were saved in the Docker data volume; check the board URL/network and rerun paperctl.cmd status."
    }
}
finally {
    Remove-Item Env:PAPER_AGENT_TOKEN -ErrorAction SilentlyContinue
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    $secureToken.Dispose()
}
