function Get-CurrentPluginType { 'dns-01' }

function Add-DnsTxt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory, Position=0)][string]$RecordName,
        [Parameter(Mandatory, Position=1)][string]$TxtValue,
        [Parameter(Mandatory)][string]$EgakumiDnsZoneResourceId,
        [Parameter(Mandatory)][string[]]$EgakumiDnsAllowedAliases,
        [Parameter(Mandatory)][string]$EgakumiDnsClientId,
        [Parameter(ValueFromRemainingArguments)]$ExtraParams
    )
    Set-EgakumiDnsChallenge $RecordName $TxtValue $EgakumiDnsZoneResourceId $EgakumiDnsAllowedAliases $EgakumiDnsClientId
}

function Remove-DnsTxt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory, Position=0)][string]$RecordName,
        [Parameter(Mandatory, Position=1)][string]$TxtValue,
        [Parameter(Mandatory)][string]$EgakumiDnsZoneResourceId,
        [Parameter(Mandatory)][string[]]$EgakumiDnsAllowedAliases,
        [Parameter(Mandatory)][string]$EgakumiDnsClientId,
        [Parameter(ValueFromRemainingArguments)]$ExtraParams
    )
    Set-EgakumiDnsChallenge $RecordName $TxtValue $EgakumiDnsZoneResourceId $EgakumiDnsAllowedAliases $EgakumiDnsClientId -Remove
}

function Save-DnsTxt {
    [CmdletBinding()]
    param([Parameter(ValueFromRemainingArguments)]$ExtraParams)
    # ARM applies record set changes immediately.
}

function ConvertTo-EgakumiDnsName([string]$Name) {
    if ($Name.EndsWith('.')) { $Name = $Name.Substring(0, $Name.Length - 1) }
    $address = $null
    if ($Name.Length -gt 253 -or -not $Name.Contains('.') -or [Net.IPAddress]::TryParse($Name, [ref]$address)) {
        throw 'Invalid Azure DNS name'
    }
    foreach ($label in $Name.Split('.')) {
        if ($label -cnotmatch '\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\z') { throw 'Invalid Azure DNS name' }
    }
    return $Name.ToLowerInvariant()
}

function Get-EgakumiDnsRecordTarget([string]$ZoneResourceId, [string[]]$AllowedAliases, [string]$RecordName) {
    $zoneMatch = [regex]::Match($ZoneResourceId,
        '\A/subscriptions/(?<subscription>[0-9a-f-]{36})/resourceGroups/(?<group>[\p{L}\p{Nd}_.()-]{1,90})/providers/Microsoft\.Network/dnsZones/(?<zone>[^/]+)\z',
        [Text.RegularExpressions.RegexOptions]::IgnoreCase)
    $subscription = [Guid]::Empty
    $group = $zoneMatch.Groups['group'].Value
    $zoneName = $zoneMatch.Groups['zone'].Value
    if (-not $zoneMatch.Success -or $group.EndsWith('.') -or $zoneName.EndsWith('.') -or
        -not [Guid]::TryParseExact($zoneMatch.Groups['subscription'].Value, 'D', [ref]$subscription) -or
        $subscription -eq [Guid]::Empty) {
        throw 'Invalid Azure public DNS zone resource ID'
    }
    $zoneName = ConvertTo-EgakumiDnsName $zoneName
    $name = ConvertTo-EgakumiDnsName $RecordName
    $suffix = '.' + $zoneName
    $aliases = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    foreach ($alias in $AllowedAliases) {
        $allowed = ConvertTo-EgakumiDnsName $alias
        if (-not $allowed.EndsWith($suffix, [StringComparison]::Ordinal) -or -not $aliases.Add($allowed)) {
            throw 'Invalid Azure DNS challenge alias configuration'
        }
    }
    if (-not $aliases.Contains($name)) { throw 'Azure DNS challenge owner is not allowed' }
    $relative = $name.Substring(0, $name.Length - $suffix.Length)
    $recordId = "/subscriptions/$subscription/resourceGroups/$group/providers/Microsoft.Network/dnsZones/$zoneName/TXT/$relative"
    $encodedGroup = [Uri]::EscapeDataString($group)
    return @{
        Id = $recordId
        Name = $relative
        DnsName = $name
        Uri = [Uri]("https://management.azure.com/subscriptions/$subscription/resourceGroups/$encodedGroup/providers/Microsoft.Network/dnsZones/$zoneName/TXT/${relative}?api-version=2018-05-01")
    }
}

function Get-EgakumiDnsArmToken([string]$ClientId) {
    try {
        # Load the existing identity client in a child scope. No token is passed
        # to Posh-ACME as a serializable plugin argument.
        $result = & {
            $ErrorActionPreference = 'Stop'
            . '/app/certificate-job.ps1' -LibraryOnly
            Get-CertificateJobToken 'Arm' $ClientId
        }
        $token = [string]$result.access_token
        if ($token -notmatch '\A[A-Za-z0-9._~+/\-]+=*\z') { throw 'Invalid token' }
        return $token
    } catch {
        throw 'Azure DNS managed identity authentication failed'
    }
}

function Invoke-EgakumiDnsArmRequest(
    [Net.Http.HttpClient]$Client, [string]$Method, [Uri]$Uri, [string]$AccessToken,
    [hashtable]$Condition = @{}, [hashtable]$Properties = $null
) {
    $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($Method), $Uri)
    try {
        $request.Headers.Authorization = [Net.Http.Headers.AuthenticationHeaderValue]::new('Bearer', $AccessToken)
        foreach ($header in $Condition.GetEnumerator()) {
            if (-not $request.Headers.TryAddWithoutValidation($header.Key, $header.Value)) {
                throw 'Invalid concurrency header'
            }
        }
        if ($null -ne $Properties) {
            $json = @{properties=$Properties} | ConvertTo-Json -Depth 12 -Compress -ErrorAction Stop
            $request.Content = [Net.Http.StringContent]::new($json, [Text.Encoding]::UTF8, 'application/json')
        }
        $response = $Client.SendAsync($request).GetAwaiter().GetResult()
        try {
            $result = @{Status=[int]$response.StatusCode; Body=$null; ETag=$null}
            if ($Method -eq 'GET' -and $result.Status -eq 200) {
                $content = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
                $result.Body = ConvertFrom-Json -InputObject $content -AsHashtable -Depth 20 -DateKind String -ErrorAction Stop
                $tags = $null
                if ($response.Headers.TryGetValues('ETag', [ref]$tags)) {
                    $tags = @($tags)
                    if ($tags.Count -ne 1) { throw 'Invalid concurrency header' }
                    $result.ETag = $tags[0]
                }
            }
            return $result
        } finally {
            $response.Dispose()
        }
    } catch {
        # HTTP exceptions and Azure response bodies can contain real identifiers.
        throw 'Azure DNS record request failed'
    } finally {
        $request.Dispose()
    }
}

function ConvertTo-EgakumiDnsArmObject($Value) {
    if ($Value -isnot [Collections.IDictionary]) { throw 'Invalid Azure DNS response object' }
    $attributes = [hashtable]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($entry in $Value.GetEnumerator()) {
        if ($attributes.ContainsKey($entry.Key)) { throw 'Invalid Azure DNS response object' }
        $attributes.Add($entry.Key, $entry.Value)
    }
    return $attributes
}

function Get-EgakumiDnsRecordState([hashtable]$Response, [hashtable]$Target) {
    $body = ConvertTo-EgakumiDnsArmObject $Response.Body
    if ($body['id'] -isnot [string] -or $body['id'] -ne $Target.Id -or
        $body['type'] -isnot [string] -or $body['type'] -ne 'Microsoft.Network/dnsZones/TXT' -or
        $body['name'] -isnot [string] -or $body['name'] -ne $Target.Name) {
        throw 'Azure DNS TXT record set identity could not be confirmed'
    }
    $seenTags = @($Response.ETag, $body['etag'] | Where-Object { $null -ne $_ })
    if ($seenTags.Count -eq 0) { throw 'Azure DNS record set is missing its concurrency token' }
    foreach ($tag in $seenTags) {
        if ($tag -isnot [string] -or $tag.Length -gt 512 -or
            $tag -notmatch '\A(?:"[^"\x00-\x20\x7f,]+"|[a-z0-9_.:+/=-]+)\z' -or
            $tag.Trim('"') -cne $seenTags[0].Trim('"')) {
            throw 'Azure DNS record set concurrency token could not be confirmed'
        }
    }
    $properties = ConvertTo-EgakumiDnsArmObject $body['properties']
    $ttl = $properties['TTL']
    $metadata = $properties['metadata']
    $aliasResource = $properties['targetResource']
    $fqdn = $properties['fqdn']
    if (($ttl -isnot [int] -and $ttl -isnot [long]) -or $ttl -lt 0 -or
        ($null -ne $metadata -and $metadata -isnot [Collections.IDictionary]) -or
        ($null -ne $aliasResource -and ($aliasResource -isnot [Collections.IDictionary] -or $aliasResource['id'])) -or
        ($null -ne $fqdn -and ($fqdn -isnot [string] -or $fqdn -notin @($Target.DnsName, ($Target.DnsName + '.'))))) {
        throw 'Azure DNS TXT record set properties could not be confirmed'
    }
    if ($null -ne $metadata) {
        foreach ($value in $metadata.Values) {
            if ($value -isnot [string]) { throw 'Azure DNS record set metadata could not be confirmed' }
        }
    }
    $records = $properties['TXTRecords']
    if ($null -eq $records) { $records = @() }
    if ($records -isnot [array]) { throw 'Azure DNS TXT values could not be confirmed' }
    foreach ($record in $records) {
        if ($record -isnot [Collections.IDictionary] -or $record['value'] -isnot [array] -or
            $record['value'].Count -eq 0 -or @($record['value'] | Where-Object { $_ -isnot [string] }).Count -ne 0) {
            throw 'Azure DNS TXT values could not be confirmed'
        }
    }
    return @{ETag=$seenTags[0]; TTL=$ttl; Metadata=$metadata; Records=$records}
}

function Set-EgakumiDnsChallenge(
    [string]$RecordName, [string]$TxtValue, [string]$ZoneResourceId,
    [string[]]$AllowedAliases, [string]$ClientId, [switch]$Remove
) {
    if ($TxtValue -cnotmatch '\A[A-Za-z0-9_-]{43}\z') { throw 'Invalid DNS-01 challenge value' }
    $identity = [Guid]::Empty
    if (-not [Guid]::TryParseExact($ClientId, 'D', [ref]$identity) -or $identity -eq [Guid]::Empty) {
        throw 'Invalid Azure DNS managed identity client ID'
    }
    $target = Get-EgakumiDnsRecordTarget $ZoneResourceId $AllowedAliases $RecordName
    $accessToken = Get-EgakumiDnsArmToken $identity.ToString()
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $false
    $http = [Net.Http.HttpClient]::new($handler)
    $http.Timeout = [TimeSpan]::FromSeconds(15)
    $createdTtl = 60
    $ownershipKey = 'egakumi-acme-owned'
    try {
        for ($attempt=0; $attempt -lt 5; $attempt++) {
            if ($attempt -gt 0) { Start-Sleep -Milliseconds (200 * $attempt) }
            $current = Invoke-EgakumiDnsArmRequest $http 'GET' $target.Uri $accessToken
            if ($current.Status -in 409, 412) { continue }
            if ($current.Status -notin 200, 404) { throw 'Azure DNS TXT record set could not be read' }

            $method = 'PUT'
            $missing = $current.Status -eq 404
            if ($missing) {
                if ($Remove) { return }
                $condition = @{'If-None-Match'='*'}
                $properties = @{TTL=$createdTtl; TXTRecords=@(@{value=@($TxtValue)}); metadata=@{$ownershipKey='true'}}
            } else {
                $existing = Get-EgakumiDnsRecordState $current $target
                $others = @($existing.Records | Where-Object { ($_['value'] -join '') -cne $TxtValue })
                $hasChallenge = $others.Count -lt $existing.Records.Count
                # An existing value satisfies Add, and an absent one satisfies Remove.
                if ($hasChallenge -ne $Remove.IsPresent) { return }

                $condition = @{'If-Match'=$existing.ETag}
                $metadata = $existing.Metadata
                if ($Remove -and $others.Count -eq 0 -and $existing.TTL -eq $createdTtl -and
                    $null -ne $metadata -and $metadata.Count -eq 1 -and $metadata[$ownershipKey] -ceq 'true') {
                    $method = 'DELETE'
                    $properties = $null
                } else {
                    # An empty externally managed set can reserve a name and
                    # carry its own TTL/metadata even without published values.
                    $records = @(if ($Remove) { $others } else { $existing.Records + @(@{value=@($TxtValue)}) })
                    $properties = @{TTL=$existing.TTL; TXTRecords=$records}
                    if ($null -ne $metadata) { $properties.metadata = $metadata }
                }
            }
            $reply = Invoke-EgakumiDnsArmRequest $http $method $target.Uri $accessToken $condition $properties
            if ($reply.Status -in 409, 412 -or ($reply.Status -eq 404 -and -not $missing)) { continue }
            if (($method -eq 'PUT' -and $reply.Status -in 200, 201) -or
                ($method -eq 'DELETE' -and $reply.Status -in 200, 204)) { return }
            throw 'Azure DNS TXT record set change failed'
        }
        throw 'Azure DNS TXT record set changed concurrently'
    } finally {
        $http.Dispose()
    }
}
