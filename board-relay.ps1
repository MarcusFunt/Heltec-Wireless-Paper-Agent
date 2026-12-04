[CmdletBinding()]
param(
    [switch]$RunServer,
    [int]$Port = 19001,
    [string]$BoardUrl = '',
    [string]$PidFile = (Join-Path $PSScriptRoot 'host\board-relay.pid')
)

$ErrorActionPreference = 'Stop'
if (-not $RunServer) {
    throw 'Start the relay through ensure-board-relay.ps1.'
}
if ($BoardUrl) {
    $parsedBoardUrl = $null
    if (-not [Uri]::TryCreate($BoardUrl, [UriKind]::Absolute, [ref]$parsedBoardUrl) -or
        $parsedBoardUrl.Scheme -notin @('http', 'https') -or
        $parsedBoardUrl.AbsolutePath -notin @('', '/') -or
        $parsedBoardUrl.Query -or $parsedBoardUrl.Fragment -or $parsedBoardUrl.UserInfo) {
        throw 'The relay target must be an HTTP(S) origin without a path, query, or credentials.'
    }
    $BoardUrl = $parsedBoardUrl.GetLeftPart([UriPartial]::Authority).TrimEnd('/')
}

$listener = [Net.HttpListener]::new()
$listener.Prefixes.Add("http://127.0.0.1:$Port/")
Add-Type -AssemblyName System.Net.Http
$handler = [Net.Http.HttpClientHandler]::new()
$handler.UseProxy = $false
$client = [Net.Http.HttpClient]::new($handler)
$client.Timeout = [TimeSpan]::FromSeconds(20)
$relayIdentity = "heltec-paper-relay/1|$BoardUrl"

function Write-Response {
    param(
        [Parameter(Mandatory = $true)]$Context,
        [Parameter(Mandatory = $true)][int]$StatusCode,
        [Parameter(Mandatory = $true)][byte[]]$Body,
        [string]$ContentType = 'application/json'
    )
    $Context.Response.StatusCode = $StatusCode
    $Context.Response.ContentType = $ContentType
    $Context.Response.ContentLength64 = $Body.Length
    $Context.Response.KeepAlive = $false
    if ($Body.Length -gt 0) {
        $Context.Response.OutputStream.Write($Body, 0, $Body.Length)
    }
    $Context.Response.Close()
}

function Write-TextResponse {
    param($Context, [int]$StatusCode, [string]$Body, [string]$ContentType = 'application/json')
    Write-Response -Context $Context -StatusCode $StatusCode -Body ([Text.Encoding]::UTF8.GetBytes($Body)) -ContentType $ContentType
}

try {
    $listener.Start()
    Set-Content -Path $PidFile -Value $PID -Encoding ascii
    while ($listener.IsListening) {
        $context = $listener.GetContext()
        try {
            $path = $context.Request.Url.AbsolutePath
            if ($path -eq '/__health' -and $context.Request.HttpMethod -eq 'GET') {
                Write-TextResponse -Context $context -StatusCode 200 -Body $relayIdentity -ContentType 'text/plain; charset=utf-8'
                continue
            }
            if ($path -eq '/__stop' -and $context.Request.HttpMethod -eq 'POST') {
                Write-TextResponse -Context $context -StatusCode 200 -Body '{"stopping":true}'
                break
            }
            if ($path -notin @('/api/status', '/api/frame')) {
                Write-TextResponse -Context $context -StatusCode 404 -Body '{"error":"Not found"}'
                continue
            }
            if (($path -eq '/api/status' -and $context.Request.HttpMethod -ne 'GET') -or
                ($path -eq '/api/frame' -and $context.Request.HttpMethod -notin @('GET', 'POST'))) {
                Write-TextResponse -Context $context -StatusCode 405 -Body '{"error":"Method not allowed"}'
                continue
            }
            if (-not $BoardUrl) {
                Write-TextResponse -Context $context -StatusCode 503 -Body '{"error":"Configure a board URL first"}'
                continue
            }

            $target = [Uri]::new($BoardUrl + $path + $context.Request.Url.Query)
            $message = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($context.Request.HttpMethod), $target)
            foreach ($name in @('Authorization', 'Accept')) {
                $value = $context.Request.Headers[$name]
                if ($value) { [void]$message.Headers.TryAddWithoutValidation($name, $value) }
            }
            if ($context.Request.ContentLength64 -gt 0) {
                $buffer = [IO.MemoryStream]::new()
                $context.Request.InputStream.CopyTo($buffer)
                $content = [Net.Http.ByteArrayContent]::new($buffer.ToArray())
                $contentType = $context.Request.Headers['Content-Type']
                if ($contentType) {
                    $content.Headers.ContentType = [Net.Http.Headers.MediaTypeHeaderValue]::Parse($contentType)
                }
                $message.Content = $content
                $buffer.Dispose()
            }

            $upstream = $client.SendAsync($message).GetAwaiter().GetResult()
            $body = $upstream.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
            $responseType = 'application/octet-stream'
            if ($upstream.Content.Headers.ContentType) {
                $responseType = $upstream.Content.Headers.ContentType.ToString()
            }
            Write-Response -Context $context -StatusCode ([int]$upstream.StatusCode) -Body $body -ContentType $responseType
            $upstream.Dispose()
            $message.Dispose()
        }
        catch {
            try { Write-TextResponse -Context $context -StatusCode 502 -Body '{"error":"Board relay request failed"}' } catch { }
        }
    }
}
finally {
    if ($listener.IsListening) { $listener.Stop() }
    $listener.Close()
    $client.Dispose()
    $handler.Dispose()
    if (Test-Path $PidFile) {
        $savedPid = (Get-Content -Raw -Path $PidFile).Trim()
        if ($savedPid -eq [string]$PID) { Remove-Item -Force -Path $PidFile }
    }
}
