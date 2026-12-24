#requires -Version 7.4
# Exercise the production profile offline. Both synthetic keys live in memory only.
using namespace System.Security.Cryptography
using namespace System.Security.Cryptography.X509Certificates

param([Parameter(Mandatory)][string] $SyntheticVault)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '../../scripts/setup/firewall_ca_crypto.ps1')

function ConvertTo-TestPublicKeyPart([byte[]] $Bytes) {
    [Convert]::ToBase64String($Bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

$rootKey = [RSA]::Create(4096)
$intermediateKey = [RSA]::Create(4096)
try {
    $public = $rootKey.ExportParameters($false)
    $profile = @{
        keyId = $SyntheticVault + '/keys/firewall-inspection-root-ca/' + ('a' * 32)
        modulus = ConvertTo-TestPublicKeyPart $public.Modulus
        exponent = ConvertTo-TestPublicKeyPart $public.Exponent
        commonName = 'Firewall Inspection Root CA'
    }
    $sign = [Func[byte[], byte[]]] {
        param([byte[]] $Digest)
        $rootKey.SignHash($Digest, [HashAlgorithmName]::SHA256, [RSASignaturePadding]::Pkcs1)
    }
    $subject = 'Firewall Inspection CA B'
    $request = [CertificateRequest]::new(
        "CN=$subject", $intermediateKey, [HashAlgorithmName]::SHA256, [RSASignaturePadding]::Pkcs1)
    $csr = [Convert]::ToBase64String($request.CreateSigningRequest())
    foreach ($days in 730, 731) {
        $profile.notAfter = [DateTimeOffset]::UtcNow.AddDays($days).ToString('o')
        $encoded = [Egakumi.FirewallCa.CertificateTool]::Run('root', (ConvertTo-Json $profile), $sign)
        $intermediate = $profile.Clone()
        $intermediate.Remove('notAfter')
        $intermediate.rootCertificate = (ConvertFrom-Json $encoded).certificate
        $intermediate.commonName = $subject
        $intermediate.csr = $csr
        $intermediate.validityDays = 730
        $earliest = [DateTimeOffset]::UtcNow.AddDays(730).ToUnixTimeSeconds()
        try {
            $encoded = [Egakumi.FirewallCa.CertificateTool]::Run('intermediate', (ConvertTo-Json $intermediate), $sign)
        } catch {
            if ($days -eq 730 -and $_.Exception.GetBaseException().Message -like '*full 730-day*') {
                continue
            }
            throw
        }
        if ($days -eq 730) { throw 'A shortened intermediate was issued.' }
        $latest = [DateTimeOffset]::UtcNow.AddDays(730).ToUnixTimeSeconds()
        $bytes = [Convert]::FromBase64String((ConvertFrom-Json $encoded).certificate)
        $issued = [X509Certificate2]::new($bytes)
        try {
            $expires = ([DateTimeOffset] $issued.NotAfter).ToUnixTimeSeconds()
            if ($expires -lt $earliest -or $expires -gt $latest) { throw 'Expected the full 730 days.' }
        } finally {
            $issued.Dispose()
        }
    }
} finally {
    $intermediateKey.Dispose()
    $rootKey.Dispose()
}
