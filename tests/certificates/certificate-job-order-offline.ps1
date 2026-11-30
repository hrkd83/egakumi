# Test the production ACA order checkpoint functions using independent, in-memory fixtures.
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'certificate-fixtures.ps1')
$ContainerJob=$true
$subscription=[Guid]::NewGuid().ToString()
$domains=@('gateway.example.com','portal.example.com')
$targets=@('gateway.validation.example.net','portal.validation.example.net')
$script:Config=[pscustomobject]@{
    certificateName='synthetic'
    dnsPlugin='Azure'
    directoryUrl='https://acme-v02.api.letsencrypt.org/directory'
    azureDnsSubscriptionId=$subscription
    azureDnsValidationZoneResourceId="/subscriptions/$subscription/resourceGroups/dns-test/providers/Microsoft.Network/dnszones/validation.example.net"
    azureDnsChallengeAliases=[pscustomobject][ordered]@{
        'portal.example.com'=$targets[1]
        'gateway.example.com'=$targets[0]
    }
}
$aliases=Read-CertificateDnsChallengeAliases $domains
$dnsClientId=[Guid]::NewGuid().ToString()
$env:CERTIFICATE_DNS_CLIENT_ID=$dnsClientId
$pluginArguments=Get-AzureDnsJobPluginArguments $aliases
if ($pluginArguments.Count -ne 3 -or $pluginArguments.EgakumiDnsZoneResourceId -cne $script:Config.azureDnsValidationZoneResourceId -or
    ($pluginArguments.EgakumiDnsAllowedAliases -join ',') -cne ($targets -join ',') -or $pluginArguments.EgakumiDnsClientId -cne $dnsClientId) {
    throw 'DNS plugin arguments must contain only the target zone, aliases and identity selector'
}
$env:CERTIFICATE_DNS_CLIENT_ID='invalid-identity'
try {
    $null=Get-AzureDnsJobPluginArguments $aliases
    throw 'Invalid DNS identity was accepted'
} catch {
    if ($_.Exception.Message -cne 'Azure DNS job identity is invalid') {throw}
}
foreach ($invalid in @(
    [pscustomobject]@{'gateway.example.com'=$targets[0]},
    [pscustomobject]@{'gateway.example.com'=$targets[0]; 'portal.example.com'=$targets[0]},
    [pscustomobject]@{'gateway.example.com'=$targets[0]; 'portal.example.com'='other.example.net'},
    [pscustomobject]@{'gateway.example.com'=$targets[0]; 'portal.example.com'='validation.example.net'}
)) {
    $script:Config.azureDnsChallengeAliases=$invalid
    try {
        $null=Read-CertificateDnsChallengeAliases $domains
        throw 'Invalid challenge alias map was accepted'
    } catch {
        if ($_.Exception.Message -notin @('Certificate DNS challenge aliases must cover the two public hostnames',
            'Invalid or duplicate certificate DNS challenge alias target')) {throw}
    }
}
$script:events=[Collections.Generic.List[string]]::new()
$script:previous=[pscustomobject]@{ location='previous-order' }
$script:actual=[pscustomobject]@{
    Name='synthetic'
    MainDomain=$domains[0]
    SANs=@($domains[1])
    identifiers=@(foreach ($domain in $domains) {[pscustomobject]@{type='dns'; value=$domain}})
    DnsAlias=$targets
    KeyLength='2048'
    Plugin=@('EgakumiAzureDns')
    location='https://acme-v02.api.letsencrypt.org/acme/order/1'
    expires=[DateTimeOffset]::UtcNow.AddDays(1).ToString('o')
    status='valid'
    certificate='synthetic-certificate'
}
$script:fresh=$script:actual

function Save-CertificateJobOrderIntent($State) { $script:events.Add($State.status) }
function Save-AcmeState { $script:events.Add('state-backed-up') }
function New-PAOrder {
    param($Domain,$Name,$Plugin,$PluginArgs,$DnsAlias,$KeyLength,$PfxPassSecure,$DnsSleep,$ValidationTimeout,[switch]$Force)
    if ($Name -ne 'synthetic' -or $Plugin -cne 'EgakumiAzureDns' -or -not $Force -or $PluginArgs -ne $pluginArguments -or
        ($Domain -join ',') -cne ($domains -join ',') -or ($DnsAlias -join ',') -cne ($targets -join ',')) {
        throw 'Unexpected order or alias mapping'
    }
    $script:events.Add('ca-request')
}
function Get-PAOrder {
    [CmdletBinding()]
    param($Name,[switch]$Refresh)
    if ($Refresh) { return $script:fresh }
    return $script:actual
}
function Get-PAAccount { return [pscustomobject]@{location='synthetic-account'; status='valid'} }
function Complete-PAOrder($Order) { $script:events.Add('completed') }
function Submit-ChallengeValidation($Order) {
    if (($Order.DnsAlias -join ',') -cne ($targets -join ',')) {throw 'Unexpected validation targets'}
    $script:events.Add('validated')
    $script:fresh.status='ready'
}
function Submit-OrderFinalize($Order) {
    $script:events.Add('finalized')
    $script:fresh.status='valid'
}

$order=New-CertificateJobOrder $script:previous $domains $pluginArguments 'synthetic' $aliases
if ($order.location -ne $script:actual.location -or $script:events -join ',' -ne 'requesting,ca-request,state-backed-up,saved') {
    throw 'ACME ordering was not protected before validation'
}

$script:events.Clear()
$intent=@{ status='requesting'; previous='previous-order' }
try {
    $null=Resolve-CertificateJobOrder $intent $script:previous $true
    throw 'Uncertain order must stop'
} catch {
    if ($_.Exception.Message -ne 'ACME issuance needs order reconciliation') {throw}
}
if ($script:events.Count) {throw 'Uncertain order caused a write'}
$reconciled=Resolve-CertificateJobOrder $intent $script:actual $true
if ($reconciled.location -ne $script:actual.location -or $script:events -join ',' -ne 'saved') {
    throw 'A saved replacement order was not reconciled'
}
$script:fresh=$script:actual.PSObject.Copy()
$script:fresh.status='pending'
Resume-ExistingAcmeOrder $reconciled $aliases
if ($script:events -join ',' -ne 'saved,validated,finalized,completed') {throw 'Resume did not use the saved alias mapping'}

$script:events.Clear()
$script:fresh=$script:actual.PSObject.Copy()
$script:fresh.status='pending'
$script:fresh.DnsAlias=@($targets[1],$targets[0])
try {
    Resume-ExistingAcmeOrder $reconciled $aliases
    throw 'A refreshed order with changed DNS challenge aliases was resumed'
} catch {
    if ($_.Exception.Message -ne 'Existing ACME order DNS challenge aliases do not match the configuration') {throw}
}
if ($script:events.Count) {throw 'Changed aliases caused an ACME action'}

. (Join-Path $PSScriptRoot '../../apps/certificate-jobs/certificate-job.ps1') -LibraryOnly
$defaultChain=[Security.Cryptography.X509Certificates.X509Chain]::new()
$testChain=[Security.Cryptography.X509Certificates.X509Chain]::new()
try {
    $anchors=(Join-Path $PSScriptRoot '../../apps/certificate-jobs/staging-ca.crt')
    Set-CertificateJobChainTrust $defaultChain 'https://acme-v02.api.letsencrypt.org/directory' $anchors
    if ($defaultChain.ChainPolicy.TrustMode -ne 'System' -or $defaultChain.ChainPolicy.CustomTrustStore.Count) {
        throw 'Production was assigned staging roots'
    }
    Set-CertificateJobChainTrust $testChain 'https://acme-staging-v02.api.letsencrypt.org/directory' $anchors
    if ($testChain.ChainPolicy.TrustMode -ne 'CustomRootTrust' -or $testChain.ChainPolicy.CustomTrustStore.Count -ne 4) {
        throw 'Staging trust roots were not restricted'
    }
} finally { $defaultChain.Dispose(); $testChain.Dispose() }
