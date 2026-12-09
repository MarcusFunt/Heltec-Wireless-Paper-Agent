param([int]$Port = 19002)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$script:Utf8 = New-Object System.Text.UTF8Encoding($false)
$null = Add-Type -AssemblyName System.Security
$script:Root = Join-Path $env:APPDATA 'Heltec Paper Agent'
$script:StorePath = Join-Path $script:Root 'credential-vault.dpapi'
$script:CapabilityPath = Join-Path $script:Root 'vault.capability'
$script:UsedNonces = @{}

function Set-PrivateAcl([string]$Path, [switch]$Directory) {
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    if ($Directory) {
        & icacls.exe $Path /inheritance:r /grant:r "*${sid}:(OI)(CI)F" | Out-Null
    } else {
        & icacls.exe $Path /inheritance:r /grant:r "*${sid}:F" | Out-Null
    }
    if ($LASTEXITCODE -ne 0) { throw 'Could not restrict credential Vault file permissions.' }
}

function Get-CapabilityKey {
    if (-not (Test-Path -LiteralPath $script:CapabilityPath -PathType Leaf)) {
        $key = New-Object byte[] 32
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
        try { $rng.GetBytes($key) } finally { $rng.Dispose() }
        $encoded = [Convert]::ToBase64String($key).TrimEnd('=').Replace('+', '-').Replace('/', '_')
        [IO.File]::WriteAllText($script:CapabilityPath, $encoded, [Text.Encoding]::ASCII)
        Set-PrivateAcl -Path $script:CapabilityPath
    }
    $encoded = (Get-Content -LiteralPath $script:CapabilityPath -Raw -Encoding ASCII).Trim()
    $base64 = $encoded.Replace('-', '+').Replace('_', '/')
    while (($base64.Length % 4) -ne 0) { $base64 += '=' }
    $key = [Convert]::FromBase64String($base64)
    if ($key.Length -lt 32) { throw 'Credential Vault capability is invalid.' }
    return ,$key
}

function Read-BodyBytes($Request) {
    if ($Request.ContentLength64 -gt 1048576) { throw 'Request is too large.' }
    $memory = New-Object System.IO.MemoryStream
    try {
        $Request.InputStream.CopyTo($memory)
        return ,$memory.ToArray()
    } finally { $memory.Dispose() }
}

function Get-Hex([byte[]]$Bytes) {
    return ([BitConverter]::ToString($Bytes)).Replace('-', '').ToLowerInvariant()
}

function Test-RpcAuthorization($Request, [byte[]]$Body) {
    if ($Request.RemoteEndPoint.Address -and -not [Net.IPAddress]::IsLoopback($Request.RemoteEndPoint.Address)) { return $false }
    $timestamp = $Request.Headers['X-Paper-Timestamp']
    $nonce = $Request.Headers['X-Paper-Nonce']
    $signature = $Request.Headers['X-Paper-Signature']
    if ([string]::IsNullOrWhiteSpace($timestamp) -or [string]::IsNullOrWhiteSpace($nonce) -or [string]::IsNullOrWhiteSpace($signature)) { return $false }
    if ($timestamp -notmatch '^\d{10}$' -or $nonce -notmatch '^[A-Za-z0-9_-]{16,96}$' -or $signature -notmatch '^[0-9a-f]{64}$') { return $false }
    $sentAt = 0L
    if (-not [long]::TryParse($timestamp, [ref]$sentAt)) { return $false }
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    if ([Math]::Abs($now - $sentAt) -gt 30) { return $false }
    foreach ($oldNonce in @($script:UsedNonces.Keys)) {
        if ($script:UsedNonces[$oldNonce] -lt ($now - 120)) { $script:UsedNonces.Remove($oldNonce) }
    }
    if ($script:UsedNonces.ContainsKey($nonce)) { return $false }
    $script:UsedNonces[$nonce] = $now
    $path = $Request.Url.AbsolutePath
    if ($Request.Url.Query) { return $false }
    $bodyHash = Get-Hex ([Security.Cryptography.SHA256]::Create().ComputeHash($Body))
    $canonical = $Request.HttpMethod.ToUpperInvariant() + "`n" + $path + "`n" + $timestamp + "`n" + $nonce + "`n" + $bodyHash
    $key = Get-CapabilityKey
    $hmac = New-Object Security.Cryptography.HMACSHA256(,$key)
    try { $expected = Get-Hex ($hmac.ComputeHash($script:Utf8.GetBytes($canonical))) }
    finally { $hmac.Dispose() }
    if ($signature.Length -ne $expected.Length) { return $false }
    $difference = 0
    for ($i = 0; $i -lt $signature.Length; $i++) { $difference = $difference -bor ([int][char]$signature[$i] -bxor [int][char]$expected[$i]) }
    return $difference -eq 0
}

function Read-ProtectedStore {
    if (-not (Test-Path -LiteralPath $script:StorePath -PathType Leaf)) { return @{ version = 2; entries = @{}; aliases = @{} } }
    try {
        $encrypted = [IO.File]::ReadAllBytes($script:StorePath)
        $plain = [Security.Cryptography.ProtectedData]::Unprotect($encrypted, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        $document = $script:Utf8.GetString($plain) | ConvertFrom-Json
        $entries = @{}
        foreach ($property in $document.entries.PSObject.Properties) { $entries[$property.Name] = [string]$property.Value }
        $aliases = @{}
        if ($document.aliases) {
            foreach ($property in $document.aliases.PSObject.Properties) { $aliases[$property.Name] = [string]$property.Value }
        }
        if ($document.version -notin @(1, 2)) { throw 'Unsupported Vault version.' }
        return @{ version = 2; entries = $entries; aliases = $aliases }
    } catch { throw 'Credential Vault data could not be decrypted or parsed.' }
}

function Write-ProtectedStore($Store) {
    $Store.version = 2
    if (-not $Store.ContainsKey('aliases')) { $Store.aliases = @{} }
    $json = $Store | ConvertTo-Json -Depth 12 -Compress
    $plain = $script:Utf8.GetBytes($json)
    $encrypted = [Security.Cryptography.ProtectedData]::Protect($plain, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
    $temporary = $script:StorePath + '.tmp'
    [IO.File]::WriteAllBytes($temporary, $encrypted)
    Set-PrivateAcl -Path $temporary
    if (Test-Path -LiteralPath $script:StorePath) {
        $backup = $script:StorePath + '.old'
        if (Test-Path -LiteralPath $backup) { [IO.File]::Delete($backup) }
        [IO.File]::Replace($temporary, $script:StorePath, $backup)
        if (Test-Path -LiteralPath $backup) { [IO.File]::Delete($backup) }
    } else {
        [IO.File]::Move($temporary, $script:StorePath)
    }
    Set-PrivateAcl -Path $script:StorePath
}

function Send-Json($Context, [int]$Status, $Value) {
    $bytes = $script:Utf8.GetBytes(($Value | ConvertTo-Json -Depth 12 -Compress))
    $Context.Response.StatusCode = $Status
    $Context.Response.ContentType = 'application/json; charset=utf-8'
    $Context.Response.Headers['Cache-Control'] = 'no-store'
    $Context.Response.Headers['X-Content-Type-Options'] = 'nosniff'
    $Context.Response.ContentLength64 = $bytes.Length
    $Context.Response.OutputStream.Write($bytes, 0, $bytes.Length)
    $Context.Response.Close()
}

function Test-ProfileReference([string]$ProfileId) {
    return $ProfileId -match '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'
}

function Resolve-ProfileOwner($Store, [string]$ProfileId) {
    if (-not (Test-ProfileReference $ProfileId)) { throw 'Profile reference is invalid.' }
    $owner = $ProfileId
    $visited = @{}
    for ($i = 0; $i -lt 16; $i++) {
        if (-not $Store.aliases.ContainsKey($owner)) { return $owner }
        if ($visited.ContainsKey($owner)) { throw 'Credential identity alias cycle detected.' }
        $visited[$owner] = $true
        $owner = [string]$Store.aliases[$owner]
        if (-not (Test-ProfileReference $owner)) { throw 'Credential identity alias is invalid.' }
    }
    throw 'Credential identity alias chain is too long.'
}

function Get-EntryKey($Payload, $Store) {
    $profileId = [string]$Payload.profile_id
    $kind = [string]$Payload.kind
    if (-not (Test-ProfileReference $profileId) -or $kind -notmatch '^[a-z][a-z0-9_/-]{0,63}$') {
        throw 'Credential reference is invalid.'
    }
    return "$(Resolve-ProfileOwner $Store $profileId)|$kind"
}

if ([string]::IsNullOrWhiteSpace($env:APPDATA)) { throw 'The interactive Windows user profile is unavailable.' }
New-Item -ItemType Directory -Force -Path $script:Root | Out-Null
Set-PrivateAcl -Path $script:Root -Directory
if (Test-Path -LiteralPath ($script:StorePath + '.old')) { [IO.File]::Delete($script:StorePath + '.old') }
$null = Get-CapabilityKey

$listener = New-Object Net.HttpListener
$listener.Prefixes.Add("http://127.0.0.1:$Port/")
$listener.Start()
Write-Output "Credential Vault listening on 127.0.0.1:$Port (DPAPI CurrentUser)."

try {
    while ($listener.IsListening) {
        $context = $listener.GetContext()
        try {
            $request = $context.Request
            $body = Read-BodyBytes $request
            if (-not (Test-RpcAuthorization $request $body)) {
                Send-Json $context 403 @{ error = 'unauthorized' }
                continue
            }
            $path = $request.Url.AbsolutePath
            if ($request.HttpMethod -eq 'GET' -and $path -eq '/v1/health') {
                Send-Json $context 200 @{ ready = $true; protection = 'dpapi-current-user' }
                continue
            }
            try {
                if ($body.Length -eq 0) { $payload = @{} }
                else { $payload = $script:Utf8.GetString($body) | ConvertFrom-Json }
                $store = Read-ProtectedStore
                if ($request.HttpMethod -eq 'POST' -and $path -eq '/v1/secret/get') {
                    $entryKey = Get-EntryKey $payload $store
                    if (-not $store.entries.ContainsKey($entryKey)) {
                        Send-Json $context 404 @{ error = 'not_found' }
                    } else {
                        Send-Json $context 200 @{ value = [string]$store.entries[$entryKey] }
                    }
                } elseif ($request.HttpMethod -eq 'POST' -and $path -eq '/v1/secret/put') {
                    $entryKey = Get-EntryKey $payload $store
                    if (-not ($payload.value -is [string]) -or $payload.value.Length -gt 262144) { throw 'Credential value is invalid.' }
                    $store.entries[$entryKey] = [string]$payload.value
                    Write-ProtectedStore $store
                    Send-Json $context 200 @{ stored = $true }
                } elseif ($request.HttpMethod -eq 'POST' -and $path -eq '/v1/secret/delete') {
                    $entryKey = Get-EntryKey $payload $store
                    if ($store.entries.ContainsKey($entryKey)) {
                        $store.entries.Remove($entryKey)
                        Write-ProtectedStore $store
                    }
                    Send-Json $context 200 @{ deleted = $true }
                } elseif ($request.HttpMethod -eq 'POST' -and $path -eq '/v1/profile/delete') {
                    $profileId = [string]$payload.profile_id
                    if (-not (Test-ProfileReference $profileId)) { throw 'Profile reference is invalid.' }
                    $owners = @{}
                    $owners[$profileId] = $true
                    $owners[(Resolve-ProfileOwner $store $profileId)] = $true
                    $changed = $true
                    while ($changed) {
                        $changed = $false
                        foreach ($alias in @($store.aliases.Keys)) {
                            if ($owners.ContainsKey([string]$store.aliases[$alias]) -and -not $owners.ContainsKey($alias)) {
                                $owners[$alias] = $true; $changed = $true
                            }
                        }
                    }
                    foreach ($key in @($store.entries.Keys)) {
                        foreach ($owner in $owners.Keys) {
                            if ($key.StartsWith("$owner|", [StringComparison]::Ordinal)) { $store.entries.Remove($key); break }
                        }
                    }
                    foreach ($alias in @($store.aliases.Keys)) {
                        if ($owners.ContainsKey($alias) -or $owners.ContainsKey([string]$store.aliases[$alias])) { $store.aliases.Remove($alias) }
                    }
                    Write-ProtectedStore $store
                    Send-Json $context 200 @{ deleted = $true }
                } elseif ($request.HttpMethod -eq 'POST' -and $path -eq '/v1/profile/rekey') {
                    $oldProfileId = [string]$payload.old_profile_id
                    $newProfileId = [string]$payload.new_profile_id
                    if (-not (Test-ProfileReference $oldProfileId) -or -not (Test-ProfileReference $newProfileId)) { throw 'Profile reference is invalid.' }
                    $oldOwner = Resolve-ProfileOwner $store $oldProfileId
                    $newOwner = Resolve-ProfileOwner $store $newProfileId
                    if ($oldOwner -ne $newOwner) {
                        $moves = @()
                        foreach ($key in @($store.entries.Keys)) {
                            if ($key.StartsWith("$oldOwner|", [StringComparison]::Ordinal)) {
                                $kind = $key.Substring($oldOwner.Length + 1)
                                $replacement = "$newOwner|$kind"
                                if ($store.entries.ContainsKey($replacement) -and $store.entries[$replacement] -cne $store.entries[$key]) {
                                    throw 'Destination identity already has different protected credentials.'
                                }
                                $moves += [PSCustomObject]@{ old_key = $key; new_key = $replacement; value = [string]$store.entries[$key] }
                            }
                        }
                        foreach ($move in $moves) {
                            $store.entries[$move.new_key] = $move.value
                            $store.entries.Remove($move.old_key)
                        }
                        foreach ($alias in @($store.aliases.Keys)) {
                            if ([string]$store.aliases[$alias] -eq $oldOwner) { $store.aliases[$alias] = $newOwner }
                        }
                        if ($oldProfileId -ne $newOwner) { $store.aliases[$oldProfileId] = $newOwner }
                        if ($oldOwner -ne $oldProfileId -and $oldOwner -ne $newOwner) { $store.aliases[$oldOwner] = $newOwner }
                        Write-ProtectedStore $store
                    }
                    Send-Json $context 200 @{ rekeyed = $true }
                } else {
                    Send-Json $context 404 @{ error = 'not_found' }
                }
            } catch {
                $reason = if ($_.Exception.InnerException) { $_.Exception.InnerException.GetType().Name } else { $_.Exception.GetType().Name }
                Send-Json $context 400 @{ error = 'invalid_request'; reason = $reason }
            }
        } catch {
            try { Send-Json $context 500 @{ error = 'vault_error' } } catch { }
        }
    }
} finally {
    $listener.Stop()
    $listener.Close()
}
