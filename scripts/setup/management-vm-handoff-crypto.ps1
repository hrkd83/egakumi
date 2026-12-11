#requires -Version 7.2

[CmdletBinding()]
param([switch]$ProtectFromStdin)

function Get-ManagementVmHandoffAssociatedData {
    param([string]$Id, [string]$EnvironmentName, [string]$Artifact)

    if ($Id -cnotmatch '\A[0-9a-f]{32}\z' -or
        $EnvironmentName.Length -gt 4 -or
        $EnvironmentName -cnotmatch '\A[a-z][a-z0-9]*(?:-[a-z0-9]+)*\z' -or
        $Artifact -cnotmatch '\A[a-zA-Z0-9][a-zA-Z0-9./_-]{0,127}\z') {
        throw 'Invalid management VM handoff metadata.'
    }

    # LF is part of the wire format on both Windows and Linux.
    return ,([System.Text.Encoding]::UTF8.GetBytes("egakumi.management-vm-handoff.v1`n$Id`n$EnvironmentName`n$Artifact"))
}

function Protect-ManagementVmHandoff {
    [OutputType([byte[]])]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][byte[]]$InputBytes,
        [Parameter(Mandatory)][byte[]]$PublicModulus,
        [Parameter(Mandatory)][byte[]]$PublicExponent,
        [Parameter(Mandatory)][string]$Id,
        [Parameter(Mandatory)][string]$EnvironmentName,
        [Parameter(Mandatory)][string]$Artifact
    )

    if ($InputBytes.Length -lt 1 -or $InputBytes.Length -gt 512KB) {
        throw 'Invalid management VM handoff input size.'
    }
    if ($PublicModulus.Length -ne 256 -or $PublicExponent.Length -gt 256) {
        throw 'Invalid management VM handoff public key.'
    }
    [byte[]]$associatedData = Get-ManagementVmHandoffAssociatedData $Id $EnvironmentName $Artifact
    $key = [byte[]]::new(32)
    $nonce = [byte[]]::new(12)
    $tag = [byte[]]::new(16)
    $ciphertext = [byte[]]::new($InputBytes.Length)
    $rsa = $null
    $random = $null
    $aes = $null
    try {
        $rsa = [System.Security.Cryptography.RSA]::Create()
        $parameters = [System.Security.Cryptography.RSAParameters]::new()
        $parameters.Modulus = $PublicModulus
        $parameters.Exponent = $PublicExponent
        $rsa.ImportParameters($parameters)
        if ($rsa.KeySize -ne 2048) {
            throw 'Invalid management VM handoff public key size.'
        }

        $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        $random.GetBytes($key)
        $random.GetBytes($nonce)
        $wrappedKey = $rsa.Encrypt($key, [System.Security.Cryptography.RSAEncryptionPadding]::OaepSHA256)
        $aes = [System.Security.Cryptography.AesGcm]::new($key)
        $aes.Encrypt($nonce, $InputBytes, $ciphertext, $tag, $associatedData)

        $payload = [byte[]]::new(284 + $ciphertext.Length)
        [System.Buffer]::BlockCopy($wrappedKey, 0, $payload, 0, 256)
        [System.Buffer]::BlockCopy($nonce, 0, $payload, 256, 12)
        [System.Buffer]::BlockCopy($tag, 0, $payload, 268, 16)
        [System.Buffer]::BlockCopy($ciphertext, 0, $payload, 284, $ciphertext.Length)
        return ,$payload
    } catch {
        throw 'Could not protect the management VM handoff.'
    } finally {
        if ($null -ne $aes) { $aes.Dispose() }
        if ($null -ne $random) { $random.Dispose() }
        if ($null -ne $rsa) { $rsa.Dispose() }
        [System.Array]::Clear($key, 0, $key.Length)
    }
}

function Unprotect-ManagementVmHandoff {
    [OutputType([byte[]])]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][byte[]]$Payload,
        [Parameter(Mandatory)][System.Security.Cryptography.RSA]$Rsa,
        [Parameter(Mandatory)][string]$Id,
        [Parameter(Mandatory)][string]$EnvironmentName,
        [Parameter(Mandatory)][string]$Artifact
    )

    $ciphertextLength = $Payload.Length - 284
    if ($ciphertextLength -lt 1 -or $ciphertextLength -gt 512KB) {
        throw 'Invalid management VM handoff payload size.'
    }
    if ($Rsa.KeySize -ne 2048) {
        throw 'Invalid management VM handoff private key size.'
    }
    [byte[]]$associatedData = Get-ManagementVmHandoffAssociatedData $Id $EnvironmentName $Artifact
    $wrappedKey = [byte[]]::new(256)
    $nonce = [byte[]]::new(12)
    $tag = [byte[]]::new(16)
    $ciphertext = [byte[]]::new($ciphertextLength)
    [System.Buffer]::BlockCopy($Payload, 0, $wrappedKey, 0, 256)
    [System.Buffer]::BlockCopy($Payload, 256, $nonce, 0, 12)
    [System.Buffer]::BlockCopy($Payload, 268, $tag, 0, 16)
    [System.Buffer]::BlockCopy($Payload, 284, $ciphertext, 0, $ciphertext.Length)

    $plaintext = [byte[]]::new($ciphertextLength)
    $key = $null
    $aes = $null
    $authenticated = $false
    try {
        $key = $Rsa.Decrypt($wrappedKey, [System.Security.Cryptography.RSAEncryptionPadding]::OaepSHA256)
        if ($key.Length -ne 32) {
            throw 'Invalid management VM handoff content key size.'
        }

        $aes = [System.Security.Cryptography.AesGcm]::new($key)
        $aes.Decrypt($nonce, $ciphertext, $tag, $plaintext, $associatedData)
        $authenticated = $true
        return ,$plaintext
    } catch {
        throw 'Could not authenticate the management VM handoff.'
    } finally {
        if ($null -ne $aes) { $aes.Dispose() }
        if ($null -ne $key) { [System.Array]::Clear($key, 0, $key.Length) }
        if (-not $authenticated) { [System.Array]::Clear($plaintext, 0, $plaintext.Length) }
    }
}

if ($ProtectFromStdin) {
    $ErrorActionPreference = 'Stop'
    $reader = $null
    $document = $null
    $plaintext = $null
    $buffer = [char[]]::new(720KB + 1)
    $result = 1
    try {
        $reader = [System.IO.StreamReader]::new([Console]::OpenStandardInput(),
            [System.Text.UTF8Encoding]::new($false, $true), $false, 4096, $true)
        $count = $reader.ReadBlock($buffer, 0, $buffer.Length)
        if ($count -eq 0 -or $count -eq $buffer.Length) {
            throw 'Invalid management VM handoff request size.'
        }
        $document = [System.Text.Json.JsonDocument]::Parse([string]::new($buffer, 0, $count))
        if ($document.RootElement.ValueKind -ne [System.Text.Json.JsonValueKind]::Object) {
            throw 'Invalid management VM handoff request.'
        }
        $fields = [System.Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
        foreach ($field in $document.RootElement.EnumerateObject()) {
            if ($field.Name -cnotin @('plaintext', 'modulus', 'exponent', 'id', 'environment', 'artifact') -or
                $field.Value.ValueKind -ne [System.Text.Json.JsonValueKind]::String -or
                -not $fields.TryAdd($field.Name, $field.Value.GetString())) {
                throw 'Invalid management VM handoff request field.'
            }
        }
        if ($fields.Count -ne 6) {
            throw 'Incomplete management VM handoff request.'
        }

        $plaintext = [Convert]::FromBase64String($fields['plaintext'])
        $payload = Protect-ManagementVmHandoff -InputBytes $plaintext `
            -PublicModulus ([Convert]::FromBase64String($fields['modulus'])) `
            -PublicExponent ([Convert]::FromBase64String($fields['exponent'])) `
            -Id $fields['id'] -EnvironmentName $fields['environment'] -Artifact $fields['artifact']
        [Console]::Out.WriteLine([Convert]::ToBase64String($payload))
        $result = 0
    } catch {
        [Console]::Error.WriteLine('Management VM handoff encryption failed.')
    } finally {
        if ($null -ne $plaintext) { [System.Array]::Clear($plaintext, 0, $plaintext.Length) }
        [System.Array]::Clear($buffer, 0, $buffer.Length)
        if ($null -ne $document) { $document.Dispose() }
        if ($null -ne $reader) { $reader.Dispose() }
    }
    exit $result
}
