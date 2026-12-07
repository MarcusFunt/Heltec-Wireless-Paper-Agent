[CmdletBinding()]
param(
    [switch]$RunServer,
    [int]$Port = 19001,
    [string]$PidFile = (Join-Path $PSScriptRoot 'host\board-relay.pid')
)

$ErrorActionPreference = 'Stop'
if (-not $RunServer) {
    throw 'Start the relay through ensure-board-relay.ps1.'
}
if ($Port -lt 1 -or $Port -gt 65535) {
    throw 'Relay port must be between 1 and 65535.'
}

$listener = [Net.HttpListener]::new()
$listener.Prefixes.Add("http://127.0.0.1:$Port/")
Add-Type -AssemblyName System.Net.Http
$handler = [Net.Http.HttpClientHandler]::new()
$handler.UseProxy = $false
$client = [Net.Http.HttpClient]::new($handler)
$client.Timeout = [TimeSpan]::FromSeconds(15)
$profiles = @{}
$relayIdentity = 'heltec-paper-relay/2|multi-profile'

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

function Write-JsonResponse {
    param($Context, [int]$StatusCode, $Value)
    $json = ConvertTo-Json -InputObject $Value -Depth 5 -Compress
    Write-Response -Context $Context -StatusCode $StatusCode -Body ([Text.Encoding]::UTF8.GetBytes($json)) -ContentType 'application/json; charset=utf-8'
}

function Test-LocalAddress {
    param([Net.IPAddress]$Address)
    if ($Address.IsIPv4MappedToIPv6) { $Address = $Address.MapToIPv4() }
    if ([Net.IPAddress]::IsLoopback($Address) -or $Address.IsIPv6LinkLocal -or $Address.IsIPv6SiteLocal) { return $true }
    $bytes = $Address.GetAddressBytes()
    if ($Address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork) {
        return ($bytes[0] -eq 10) -or
            ($bytes[0] -eq 172 -and $bytes[1] -ge 16 -and $bytes[1] -le 31) -or
            ($bytes[0] -eq 192 -and $bytes[1] -eq 168) -or
            ($bytes[0] -eq 169 -and $bytes[1] -eq 254) -or
            ($bytes[0] -eq 100 -and $bytes[1] -ge 64 -and $bytes[1] -le 127)
    }
    if ($Address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetworkV6) {
        return ($bytes[0] -band 0xFE) -eq 0xFC
    }
    return $false
}

function Get-ValidatedBoardUrl {
    param([string]$Value)
    $target = $null
    if (-not [Uri]::TryCreate($Value, [UriKind]::Absolute, [ref]$target) -or
        $target.Scheme -notin @('http', 'https') -or
        $target.AbsolutePath -notin @('', '/') -or
        $target.Query -or $target.Fragment -or $target.UserInfo) {
        throw 'Board URL must be an HTTP(S) origin without a path, query, fragment, or credentials.'
    }
    $addresses = @()
    try { $addresses = [Net.Dns]::GetHostAddresses($target.DnsSafeHost) } catch { }
    if ($addresses.Count -eq 0 -or @($addresses | Where-Object { -not (Test-LocalAddress $_) }).Count -gt 0) {
        throw 'Relay targets must resolve only to private, link-local, or loopback addresses.'
    }
    return $target.GetLeftPart([UriPartial]::Authority).TrimEnd('/')
}

function Invoke-BoardRequest {
    param(
        [string]$BaseUrl,
        [string]$Path,
        [string]$Method,
        [string]$Authorization,
        [byte[]]$Body = $null,
        [string]$ContentType = 'application/octet-stream'
    )
    [void](Get-ValidatedBoardUrl $BaseUrl)
    $target = [Uri]::new($BaseUrl + $Path)
    $message = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($Method), $target)
    if ($Authorization) { [void]$message.Headers.TryAddWithoutValidation('Authorization', $Authorization) }
    [void]$message.Headers.TryAddWithoutValidation('Accept', 'application/json, application/octet-stream')
    if ($null -ne $Body) {
        $message.Content = [Net.Http.ByteArrayContent]::new($Body)
        $message.Content.Headers.ContentType = [Net.Http.Headers.MediaTypeHeaderValue]::Parse($ContentType)
    }
    try {
        $upstream = $client.SendAsync($message).GetAwaiter().GetResult()
        try {
            return @{
                StatusCode = [int]$upstream.StatusCode
                Body = $upstream.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
                ContentType = if ($upstream.Content.Headers.ContentType) { $upstream.Content.Headers.ContentType.ToString() } else { 'application/octet-stream' }
            }
        }
        finally { $upstream.Dispose() }
    }
    finally { $message.Dispose() }
}

function Read-RequestBody {
    param($Context, [long]$MaximumBytes)
    $length = $Context.Request.ContentLength64
    if ($length -lt 0 -or $length -gt $MaximumBytes) { throw 'Request body is too large or has no declared length.' }
    $buffer = [IO.MemoryStream]::new()
    try {
        $Context.Request.InputStream.CopyTo($buffer)
        if ($buffer.Length -ne $length) { throw 'Request body length did not match Content-Length.' }
        return $buffer.ToArray()
    }
    finally { $buffer.Dispose() }
}

function Register-Profile {
    param($Context, [string]$ProfileId)
    if ($Context.Request.HttpMethod -ne 'POST') {
        Write-JsonResponse $Context 405 @{ code = 'method_not_allowed'; error = 'Method not allowed' }
        return
    }
    if ($Context.Request.Url.Query) {
        Write-JsonResponse $Context 400 @{ code = 'invalid_request'; error = 'Query strings are not accepted' }
        return
    }
    if ($ProfileId -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') {
        Write-JsonResponse $Context 400 @{ code = 'invalid_profile'; error = 'A valid device profile ID is required' }
        return
    }
    try {
        $raw = Read-RequestBody $Context 8192
        $registration = [Text.Encoding]::UTF8.GetString($raw) | ConvertFrom-Json
        if ($registration.id -ne $ProfileId -or [string]::IsNullOrWhiteSpace($registration.url) -or $registration.token -notmatch '^[0-9a-fA-F]{64}$') {
            Write-JsonResponse $Context 400 @{ code = 'invalid_profile'; error = 'Profile ID, board URL, and 64-character token are required' }
            return
        }
        $baseUrl = Get-ValidatedBoardUrl ([string]$registration.url)
        $probe = Invoke-BoardRequest -BaseUrl $baseUrl -Path '/api/status' -Method 'GET' -Authorization ('Bearer ' + [string]$registration.token)
        if ($probe.StatusCode -eq 401 -or $probe.StatusCode -eq 403) {
            Write-JsonResponse $Context 401 @{ code = 'invalid_credentials'; error = 'Board rejected this profile token' }
            return
        }
        if ($probe.StatusCode -ne 200) {
            Write-JsonResponse $Context 502 @{ code = 'relay_failure'; error = 'Relay could not verify the selected board profile' }
            return
        }
        $status = [Text.Encoding]::UTF8.GetString($probe.Body) | ConvertFrom-Json
        $width = [int]$status.width
        $height = [int]$status.height
        $frameBytes = [int]$status.frame_bytes
        if ($width -lt 1 -or $width -gt 800 -or $height -lt 1 -or $height -gt 480 -or $frameBytes -ne ([math]::Ceiling($width / 8.0) * $height)) {
            Write-JsonResponse $Context 502 @{ code = 'relay_failure'; error = 'Board returned invalid display dimensions' }
            return
        }
        # Only the URL is retained. The API token is used for this probe and is discarded.
        $profiles[$ProfileId] = $baseUrl
        Write-JsonResponse $Context 200 @{
            registered = $true
            id = $ProfileId
            width = $width
            height = $height
            frame_bytes = $frameBytes
            model = if ($status.board_model) { $status.board_model } elseif ($status.model) { $status.model } else { $status.device }
            firmware = $status.firmware
        }
    }
    catch {
        Write-JsonResponse $Context 400 @{ code = 'invalid_profile'; error = 'Board profile registration failed validation' }
    }
}

try {
    $listener.Start()
    Set-Content -Path $PidFile -Value $PID -Encoding ascii
    while ($listener.IsListening) {
        $context = $listener.GetContext()
        try {
            $path = $context.Request.Url.AbsolutePath
            if ($path -eq '/__health' -and $context.Request.HttpMethod -eq 'GET') {
                Write-Response -Context $context -StatusCode 200 -Body ([Text.Encoding]::UTF8.GetBytes($relayIdentity)) -ContentType 'text/plain; charset=utf-8'
                continue
            }
            if ($path -eq '/__stop' -and $context.Request.HttpMethod -eq 'POST') {
                Write-JsonResponse $context 200 @{ stopping = $true }
                break
            }
            if ($path -eq '/__profiles/register') {
                Register-Profile $context $context.Request.Headers['X-Paper-Device-ID']
                continue
            }
            if ($path -notin @('/api/status', '/api/frame')) {
                Write-JsonResponse $context 404 @{ code = 'not_found'; error = 'Not found' }
                continue
            }
            if ($context.Request.Url.Query) {
                Write-JsonResponse $context 400 @{ code = 'invalid_request'; error = 'Query strings are not accepted' }
                continue
            }
            $method = $context.Request.HttpMethod
            if (($path -eq '/api/status' -and $method -ne 'GET') -or
                ($path -eq '/api/frame' -and $method -notin @('GET', 'POST'))) {
                Write-JsonResponse $context 405 @{ code = 'method_not_allowed'; error = 'Method not allowed' }
                continue
            }
            $profileId = $context.Request.Headers['X-Paper-Device-ID']
            if (-not $profileId -or $profileId -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') {
                Write-JsonResponse $context 400 @{ code = 'invalid_profile'; error = 'A valid device profile ID is required' }
                continue
            }
            if (-not $profiles.ContainsKey($profileId)) {
                Write-JsonResponse $context 404 @{ code = 'offline'; error = 'Display profile is not registered with the relay' }
                continue
            }
            $body = $null
            if ($method -eq 'POST') {
                try { $body = Read-RequestBody $context 65536 }
                catch {
                    Write-JsonResponse $context 413 @{ code = 'invalid_request'; error = 'Frame request is too large' }
                    continue
                }
            }
            $authorization = $context.Request.Headers['Authorization']
            $contentType = $context.Request.Headers['Content-Type']
            try {
                $upstream = Invoke-BoardRequest -BaseUrl $profiles[$profileId] -Path $path -Method $method -Authorization $authorization -Body $body -ContentType $contentType
                Write-Response -Context $context -StatusCode $upstream.StatusCode -Body $upstream.Body -ContentType $upstream.ContentType
            }
            catch {
                Write-JsonResponse $context 502 @{ code = 'relay_failure'; error = 'Relay could not reach the selected display' }
            }
        }
        catch {
            try { Write-JsonResponse $context 500 @{ code = 'relay_failure'; error = 'Board relay request failed' } } catch { }
        }
    }
}
finally {
    if ($listener.IsListening) { $listener.Stop() }
    $listener.Close()
    $client.Dispose()
    $handler.Dispose()
    if (Test-Path -LiteralPath $PidFile) {
        $savedPid = (Get-Content -Raw -LiteralPath $PidFile).Trim()
        if ($savedPid -eq [string]$PID) { Remove-Item -Force -LiteralPath $PidFile }
    }
}
