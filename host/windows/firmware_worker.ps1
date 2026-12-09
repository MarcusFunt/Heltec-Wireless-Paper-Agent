[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('FirmwareBuilder', 'UsbEnumerator', 'UsbProvisioner', 'OtaUpdater')]
    [string]$WorkerName
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$workerPython = $env:PAPER_AGENT_WORKER_PYTHON
if ([string]::IsNullOrWhiteSpace($workerPython) -or -not (Test-Path -LiteralPath $workerPython -PathType Leaf)) {
    throw 'The isolated firmware worker Python is missing. Run Install.cmd to install the pinned firmware tools.'
}
$request = [Console]::In.ReadToEnd()
if ([string]::IsNullOrWhiteSpace($request) -or $request.Length -gt 1048576) {
    throw 'Firmware worker request is missing or too large.'
}

$hostPath = Join-Path $repoRoot 'host'
$oldPythonPath = $env:PYTHONPATH
$env:PYTHONPATH = if ($oldPythonPath) { "$hostPath;$oldPythonPath" } else { $hostPath }
$env:PAPER_AGENT_REPO_ROOT = $repoRoot
$env:PAPER_AGENT_PLATFORMIO_PYTHON = $workerPython

$start = New-Object System.Diagnostics.ProcessStartInfo
$start.FileName = $workerPython
$start.Arguments = "-m paper_agent.firmware_worker --worker-name $WorkerName"
$start.WorkingDirectory = $repoRoot
$start.UseShellExecute = $false
$start.CreateNoWindow = $true
$start.RedirectStandardInput = $true
$start.RedirectStandardOutput = $true
$start.RedirectStandardError = $true
$process = New-Object System.Diagnostics.Process
$process.StartInfo = $start
if (-not $process.Start()) { throw 'Could not start the named firmware worker.' }
$null = $process.BeginErrorReadLine()
$process.StandardInput.WriteLine($request.TrimEnd("`r", "`n"))
$process.StandardInput.Close()
while ($null -ne ($line = $process.StandardOutput.ReadLine())) {
    if ($line.Length -le 8192) {
        [Console]::Out.WriteLine($line)
        [Console]::Out.Flush()
    }
}
$process.WaitForExit()
$exitCode = $process.ExitCode
$process.Dispose()
exit $exitCode
