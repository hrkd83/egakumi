# Exercise DNS changes with in-memory responses. No token endpoint or Azure calls.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '../../apps/certificate-jobs/plugins/EgakumiAzureDns.ps1')

$subscription = [Guid]::NewGuid().ToString()
$identity = [Guid]::NewGuid().ToString()
$ownerName = 'gateway.validation.example.com'
$digest = 'A' * 43
$zoneId = "/subscriptions/$subscription/resourceGroups/dns-test/providers/Microsoft.Network/dnsZones/validation.example.com"
$pluginArgs = @{
    EgakumiDnsZoneResourceId = $zoneId
    EgakumiDnsAllowedAliases = @($ownerName, 'portal.validation.example.com')
    EgakumiDnsClientId = $identity
}
$script:target = Get-EgakumiDnsRecordTarget $zoneId $pluginArgs.EgakumiDnsAllowedAliases $ownerName

function Reset-DnsResponses([hashtable[]]$Responses) {
    $script:requests = [Collections.Generic.List[hashtable]]::new()
    $script:responses = [Collections.Generic.Queue[hashtable]]::new()
    foreach ($reply in $Responses) { $script:responses.Enqueue($reply) }
}

function Get-EgakumiDnsArmToken([string]$ClientId) {
    if ($ClientId -cne $identity) { throw 'Incorrect UAMI' }
    return 'dummy-arm-token'
}

function Invoke-EgakumiDnsArmRequest($Client, $Method, $Uri, $AccessToken, $Condition = @{}, $Properties = $null) {
    if ($Uri -ne $script:target.Uri -or $AccessToken -cne 'dummy-arm-token') { throw 'Incorrect ARM request' }
    $script:requests.Add(@{Method=$Method; Condition=$Condition; Properties=$Properties})
    return $script:responses.Dequeue()
}

function Existing-DnsRecord([object[]]$Records, [hashtable]$Metadata, [int]$Ttl = 300) {
    # Exercise case-insensitive ARM response property names.
    $properties = [Collections.Specialized.OrderedDictionary]::new([StringComparer]::Ordinal)
    $properties.Add('txtRecords', $Records)
    $properties.Add('TTL', $Ttl)
    $properties.Add('metadata', $Metadata)
    return @{
        Status = 200
        ETag = '"revision-1"'
        Body = @{
            id = $script:target.Id; name = $script:target.Name; type = 'Microsoft.Network/dnsZones/TXT'
            etag = 'revision-1'
            properties = $properties
        }
    }
}

function Assert-DnsFailure([scriptblock]$Action, [string]$Expected) {
    try {
        & $Action
    } catch {
        if ($_.Exception.Message -cne $Expected) { throw }
        return
    }
    throw 'Expected DNS plugin failure'
}

if ((Get-CurrentPluginType) -cne 'dns-01') { throw 'Wrong plugin type' }
Reset-DnsResponses @()
Assert-DnsFailure { Add-DnsTxt 'other.validation.example.com' $digest @pluginArgs } 'Azure DNS challenge owner is not allowed'
Assert-DnsFailure {
    $invalid = $pluginArgs.Clone()
    $invalid.EgakumiDnsZoneResourceId = $zoneId + '?unexpected=true'
    Add-DnsTxt $ownerName $digest @invalid
} 'Invalid Azure DNS name'
if ($script:requests.Count -ne 0) { throw 'Invalid DNS inputs accessed ARM' }

$external = @{value=@('unrelated-', 'chunks')}
$externalMetadata = @{owner='external'; date='2026-01-01T00:00:00Z'}
Reset-DnsResponses @(
    @{Status=404}, @{Status=412},
    (Existing-DnsRecord @($external) $externalMetadata), @{Status=404},
    @{Status=404}, @{Status=201}
)
Add-DnsTxt 'GATEWAY.validation.example.com.' $digest @pluginArgs
if ($script:requests.Count -ne 6 -or $script:requests[1].Condition['If-None-Match'] -cne '*' -or
    $script:requests[3].Condition['If-Match'] -cne '"revision-1"' -or
    $script:requests[5].Condition['If-None-Match'] -cne '*') { throw 'Create/update retry lost concurrency protection' }
$intermediate = $script:requests[3].Properties
if ($intermediate.TTL -ne 300 -or $intermediate.metadata.date -cne $externalMetadata.date -or
    $intermediate.TXTRecords.Count -ne 2 -or $intermediate.TXTRecords[0].value.Count -ne 2 -or
    ($intermediate.TXTRecords[0].value -join '') -cne 'unrelated-chunks') { throw 'Existing TXT configuration changed' }

$challenge = @{value=@($digest.Substring(0, 20), $digest.Substring(20))}
$caseDistinct = @{value=@($digest.ToLowerInvariant())}
Reset-DnsResponses @((Existing-DnsRecord @($challenge, $caseDistinct) $externalMetadata))
Add-DnsTxt $ownerName $digest @pluginArgs
if ($script:requests.Count -ne 1) { throw 'Duplicate challenge modified an existing set' }

Reset-DnsResponses @(
    (Existing-DnsRecord @($challenge, $caseDistinct, $external) $externalMetadata),
    @{Status=409},
    (Existing-DnsRecord @($challenge, $caseDistinct, $external) $externalMetadata),
    @{Status=200}
)
Remove-DnsTxt $ownerName $digest @pluginArgs
$cleanup = $script:requests[3]
if ($script:requests.Count -ne 4 -or $cleanup.Method -cne 'PUT' -or
    $cleanup.Condition['If-Match'] -cne '"revision-1"' -or $cleanup.Properties.TTL -ne 300 -or
    $cleanup.Properties.metadata.owner -cne 'external' -or $cleanup.Properties.TXTRecords.Count -ne 2 -or
    $cleanup.Properties.TXTRecords[0].value[0] -cne $digest.ToLowerInvariant()) {
    throw 'Cleanup failed to preserve unrelated TXT values, metadata or TTL'
}

Reset-DnsResponses @((Existing-DnsRecord @($challenge) $externalMetadata), @{Status=200})
Remove-DnsTxt $ownerName $digest @pluginArgs
$cleanup = $script:requests[1]
if ($cleanup.Method -cne 'PUT' -or $cleanup.Properties.TXTRecords.Count -ne 0 -or
    $cleanup.Properties.metadata.owner -cne 'external') { throw 'Cleanup did not preserve the existing empty set' }

Reset-DnsResponses @(
    (Existing-DnsRecord @($challenge) @{'egakumi-acme-owned'='true'} -Ttl 60),
    @{Status=204}
)
Remove-DnsTxt $ownerName $digest @pluginArgs
if ($script:requests[1].Method -cne 'DELETE' -or $script:requests[1].Condition['If-Match'] -cne '"revision-1"') {
    throw 'Removing a plugin-owned set was not conditional'
}

Reset-DnsResponses @(@{Status=404})
Remove-DnsTxt $ownerName $digest @pluginArgs
if ($script:requests.Count -ne 1) { throw 'Missing set cleanup was not idempotent' }

$invalid = Existing-DnsRecord @($challenge) $externalMetadata
$invalid.ETag = '*'
Reset-DnsResponses @($invalid)
Assert-DnsFailure { Remove-DnsTxt $ownerName $digest @pluginArgs } 'Azure DNS record set concurrency token could not be confirmed'
if ($script:requests.Count -ne 1) { throw 'Invalid ETag permitted a write' }
