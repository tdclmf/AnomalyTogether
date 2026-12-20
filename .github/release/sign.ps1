#Requires -Version 7.5
using namespace System.Security.Cryptography
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Join-Path $env:RUNNER_TEMP 'netsync-release')
$trusted = 'bee912fa1ed32d20da3d39141581bae1566cdda460ed531369d210ed52aafbb2'

function Read-Signed([string]$Path) {
    $record = Get-Content -Raw -LiteralPath $Path | ConvertFrom-Json
    $data = [Convert]::FromBase64String($record.payload)
    if (!$signer.VerifyData($data, [Convert]::FromBase64String($record.signature), [HashAlgorithmName]::SHA256)) {
        throw "Signature mismatch on $Path"
    }
    [Text.Encoding]::UTF8.GetString($data)
}

function Write-Signed([string]$Path, [string]$Json) {
    $data = [Text.Encoding]::UTF8.GetBytes($Json)
    $signature = $signer.SignData($data, [HashAlgorithmName]::SHA256)
    if ($signature.Length -ne 64) { throw 'Expected a P-256 signature' }
    @{ payload = [Convert]::ToBase64String($data); signature = [Convert]::ToBase64String($signature) } |
        ConvertTo-Json -Compress | Set-Content -LiteralPath $Path -Encoding ascii
    if ((Read-Signed $Path) -cne $Json) { throw "Failed to verify $Path" }
}

if (!$env:AT_SIGNING_KEY) { throw 'Missing AT_SIGNING_KEY in the netsync-release environment' }
try {
    $key = [CngKey]::Import([Convert]::FromBase64String($env:AT_SIGNING_KEY), [CngKeyBlobFormat]::EccPrivateBlob)
    $public = $key.Export([CngKeyBlobFormat]::EccPublicBlob)
    if ([Convert]::ToHexString([SHA256]::HashData($public)) -ne $trusted) {
        throw 'The signing key does not match the key trusted by Netsync'
    }
    $signer = [ECDsaCng]::new($key)
    $index = @{format = 1; channels = @{}; builds = @()}
    if (Test-Path previous.json) {
        $index = Read-Signed previous.json | ConvertFrom-Json -AsHashtable -DateKind String
        if ($index.format -ne 1 -or $index.channels -isnot [System.Collections.IDictionary] -or $index.builds -isnot [array]) {
            throw 'Invalid existing release index'
        }
    }
    $entry = Get-Content -Raw entry.json | ConvertFrom-Json -AsHashtable -DateKind String
    $id = $entry.build_id
    if ($id -cne $env:BUILD_ID -or $index.builds.build_id -contains $id -or [string]$index.channels.stable -ge $id) {
        throw 'Build is already indexed or would roll stable back'
    }
    $index.builds = @($index.builds) + $entry
    $index.channels.stable = $id
    if ([string]$index.channels.experimental -lt $id) { $index.channels.experimental = $id }

    $manifest = Get-Content -Raw files.json
    if (Test-Path manifest.json) {
        if ((Read-Signed manifest.json) -cne $manifest) { throw 'A different manifest exists for this build' }
    } else {
        Write-Signed manifest.json $manifest
    }
    if (Test-Path draft-index.json) {
        $draft = Read-Signed draft-index.json | ConvertFrom-Json -AsHashtable -DateKind String
        if ($draft.format -ne 1 -or $draft.builds.Count -ne 1 -or $draft.channels.stable -cne $id -or
            $draft.channels.experimental -cne $id -or
            ($draft.builds[0] | ConvertTo-Json -Depth 20 -Compress) -cne ($entry | ConvertTo-Json -Depth 20 -Compress)) {
            throw 'The unpublished index points to a different build'
        }
        Copy-Item draft-index.json index.json
    } else {
        Write-Signed index.json ($index | ConvertTo-Json -Depth 20 -Compress)
    }
} finally {
    if ($signer) { $signer.Dispose() }
    if ($key) { $key.Dispose() }
}
