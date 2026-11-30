# The Python entry point holds and renews the Blob lease for this process.
param(
    [ValidateSet('tls')][string]$Mode,
    [ValidateSet('initial', 'renew', 'check')][string]$Action,
    [switch]$LibraryOnly
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function New-CertificateHttpClient {
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(15)
    return $client
}

function Get-CertificateJobToken(
    [ValidateSet('Vault', 'Storage', 'Arm')][string]$Service,
    [string]$ClientId,
    [Uri]$VaultOrigin = $null
) {
    $identifier = [Guid]::Empty
    if (-not [Guid]::TryParse($ClientId, [ref]$identifier) -or $identifier -eq [Guid]::Empty) {
        throw 'Invalid certificate job identity request'
    }
    $resource = switch ($Service) {
        'Vault' {
            if ($null -eq $VaultOrigin -or $VaultOrigin.Scheme -ne 'https' -or -not $VaultOrigin.IsDefaultPort -or
                $VaultOrigin.UserInfo -or $VaultOrigin.Query -or $VaultOrigin.Fragment -or
                $VaultOrigin.AbsolutePath -ne '/' -or $VaultOrigin.Host -cnotmatch '^[a-z0-9-]{3,24}\.vault\.azure\.net$') {
                throw 'Invalid certificate vault origin'
            }
            # Key Vault token audience is the Azure service DNS suffix,
            # shared by every instance of the validated Vault endpoint.
            'https://' + $VaultOrigin.Host.Substring($VaultOrigin.Host.IndexOf('.') + 1)
        }
        'Storage' {
            $storageAudience = [Uri]$env:CERTIFICATE_STORAGE_AUDIENCE
            if (-not $storageAudience.IsAbsoluteUri -or $storageAudience.Scheme -ne 'https' -or
                -not $storageAudience.IsDefaultPort -or $storageAudience.UserInfo -or $storageAudience.Query -or
                $storageAudience.Fragment -or $storageAudience.AbsolutePath -ne '/') {
                throw 'Invalid certificate storage audience'
            }
            $storageAudience.AbsoluteUri
        }
        'Arm' { 'https://management.azure.com/' }
    }
    $location = [Uri]$env:IDENTITY_ENDPOINT
    $address = $null
    if (-not $location.IsAbsoluteUri -or $location.Scheme -ne 'http' -or $location.UserInfo -or
        $location.Query -or $location.Fragment -or -not $env:IDENTITY_HEADER -or
        ($location.Host -ne 'localhost' -and (-not [Net.IPAddress]::TryParse($location.Host, [ref]$address) -or
        (-not [Net.IPAddress]::IsLoopback($address) -and -not $address.IsIPv6LinkLocal -and $location.Host -notmatch '^169\.254\.')))) {
        throw 'Invalid local managed identity endpoint'
    }
    $resourceValue = [Uri]::EscapeDataString($Resource)
    $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Get, "$($location.AbsoluteUri)?api-version=2019-08-01&resource=$resourceValue&client_id=$identifier")
    $client = New-CertificateHttpClient
    try {
        $request.Headers.Add('X-IDENTITY-HEADER', $env:IDENTITY_HEADER)
        $response = $client.SendAsync($request).GetAwaiter().GetResult()
        try {
            if (-not $response.IsSuccessStatusCode) { throw 'Certificate job identity authentication failed' }
            $token = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
            if (-not $token.access_token -or [long]$token.expires_on -le [DateTimeOffset]::UtcNow.AddSeconds(60).ToUnixTimeSeconds()) {
                throw 'Certificate job identity response is unavailable'
            }
            return $token
        } finally { $response.Dispose() }
    } finally { $request.Dispose(); $client.Dispose() }
}

function Set-CertificateJobChainTrust(
    [Security.Cryptography.X509Certificates.X509Chain]$Chain,
    [string]$DirectoryUrl,
    [string]$AnchorsPath = '/app/staging-ca.crt'
) {
    # The four public staging roots are documented by Let's Encrypt:
    # These roots never enter the OS trust store or production verification.
    if ($DirectoryUrl -cne 'https://acme-staging-v02.api.letsencrypt.org/directory') { return }
    $anchors = [Security.Cryptography.X509Certificates.X509Certificate2Collection]::new()
    $anchors.ImportFromPemFile($AnchorsPath)
    $expected = @(
        'e70570a989f8565aabdf7cae27abd1621872d6a3f811e3fef27e3dba02912198'
        '9b2a339fe6a3e85585c4cd75536cb8c1cf7cd603b9a64bec2521858ae48da85d'
        'b59bfc0ba52daf849853b7324a91e82f031db3397f35644157352cde6384b56c'
        'ef115fb59e040ff39d15fd8f3ef54063c704321d83cb081213272f77d3091672'
    )
    $actual = @($anchors | ForEach-Object {
        $_.GetCertHashString([Security.Cryptography.HashAlgorithmName]::SHA256).ToLowerInvariant()
    })
    if ($actual.Count -ne $expected.Count -or @(Compare-Object ($actual | Sort-Object) ($expected | Sort-Object)).Count) {
        throw 'Unexpected ACME staging trust roots'
    }
    $Chain.ChainPolicy.TrustMode = [Security.Cryptography.X509Certificates.X509ChainTrustMode]::CustomRootTrust
    $Chain.ChainPolicy.CustomTrustStore.AddRange($anchors)
}

if ($LibraryOnly) { return }
try {
    $workerAction = if ($Action -eq 'initial') { 'Install' } else { 'Renew' }
    if ($Action -ne 'renew' -and $env:CERTIFICATE_ROTATE_FROM_THUMBPRINT) { throw 'Invalid TLS operation' }
    & '/app/certificate.ps1' -Action $workerAction -PublicConfigJson $env:CERTIFICATE_CONFIG_JSON -ContainerJob -CheckOnly:($Action -eq 'check') -RotateFromThumbprint $env:CERTIFICATE_ROTATE_FROM_THUMBPRINT
    exit $LASTEXITCODE
} catch {
    Write-Output 'CERTIFICATE_STAGE:job-configuration'
    exit 1
}
