#requires -Version 7.2

$ErrorActionPreference = 'Stop'
$crypto = Join-Path $PSScriptRoot '../../scripts/setup/management-vm-handoff-crypto.ps1'
. $crypto

function Assert-HandoffCheck([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

function Assert-HandoffRejected([scriptblock]$Action, [string]$Message) {
    try { & $Action > $null } catch { return }
    throw $Message
}

function Invoke-HandoffEncryptionProcess([string]$Request) {
    $start = [System.Diagnostics.ProcessStartInfo]::new([Environment]::ProcessPath)
    $start.UseShellExecute = $false
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardInputEncoding = [System.Text.UTF8Encoding]::new($false, $true)
    foreach ($argument in @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', $crypto, '-ProtectFromStdin')) {
        $start.ArgumentList.Add($argument)
    }
    $process = [System.Diagnostics.Process]::Start($start)
    try {
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $process.StandardInput.Write($Request)
        $process.StandardInput.Close()
        if (-not $process.WaitForExit(20000)) {
            $process.Kill($true)
            throw 'The encryption process timed out.'
        }
        return @{ ExitCode = $process.ExitCode; Stdout = $stdout.GetAwaiter().GetResult();
                  Stderr = $stderr.GetAwaiter().GetResult() }
    } finally {
        $process.Dispose()
    }
}

$private = [System.Security.Cryptography.RSA]::Create(2048)
$other = [System.Security.Cryptography.RSA]::Create(2048)
try {
    $public = $private.ExportParameters($false)
    $binding = @{ Id = '11111111111141118111111111111111'; EnvironmentName = 'dev'; Artifact = 'state/latest.json' }
    $publicKey = @{ PublicModulus = $public.Modulus; PublicExponent = $public.Exponent }
    $plain = [Convert]::FromHexString('00227f80ff')

    $payload = Protect-ManagementVmHandoff -InputBytes $plain @publicKey @binding
    Assert-HandoffCheck ($payload -is [byte[]] -and $payload.Length -eq (284 + $plain.Length)) 'Unexpected encrypted wire format or return type.'
    $decoded = Unprotect-ManagementVmHandoff -Payload $payload -Rsa $private @binding
    Assert-HandoffCheck ($decoded -is [byte[]] -and [Convert]::ToHexString($decoded) -ceq '00227F80FF') 'Plaintext bytes did not round trip.'

    # Read the wire format independently from the helper, including the literal LF binding.
    $wrapped = [byte[]]$payload[0..255]
    $nonce = [byte[]]$payload[256..267]
    $tag = [byte[]]$payload[268..283]
    $encrypted = [byte[]]$payload[284..($payload.Length - 1)]
    $wireKey = $private.Decrypt($wrapped, [System.Security.Cryptography.RSAEncryptionPadding]::OaepSHA256)
    $wireAes = [System.Security.Cryptography.AesGcm]::new($wireKey)
    try {
        $wireAad = [System.Text.Encoding]::UTF8.GetBytes("egakumi.management-vm-handoff.v1`n11111111111141118111111111111111`ndev`nstate/latest.json")
        $wirePlain = [byte[]]::new($plain.Length)
        $wireAes.Decrypt($nonce, $encrypted, $tag, $wirePlain, $wireAad)
        Assert-HandoffCheck ([Convert]::ToHexString($wirePlain) -ceq '00227F80FF') 'Wire offsets or binding disagreed.'
    } finally {
        $wireAes.Dispose()
        [System.Array]::Clear($wireKey, 0, $wireKey.Length)
    }

    foreach ($offset in @(0, 256, 268, 284)) {
        $corrupt = $payload.Clone()
        $corrupt[$offset] = $corrupt[$offset] -bxor 1
        Assert-HandoffRejected { Unprotect-ManagementVmHandoff -Payload $corrupt -Rsa $private @binding } 'Modified envelope was accepted.'
    }
    Assert-HandoffRejected { Unprotect-ManagementVmHandoff -Payload $payload -Rsa $other @binding } 'Wrong recipient key was accepted.'
    foreach ($field in $binding.Keys) {
        $changed = $binding.Clone()
        $changed[$field] = @{ Id = '22222222222242228222222222222222'; EnvironmentName = 'stg'; Artifact = 'params.local.json' }[$field]
        Assert-HandoffRejected { Unprotect-ManagementVmHandoff -Payload $payload -Rsa $private @changed } 'Wrong metadata binding was accepted.'
    }
    $invalidBinding = $binding.Clone()
    $invalidBinding['Artifact'] = "state`nlatest.json"
    Assert-HandoffRejected { Protect-ManagementVmHandoff -InputBytes $plain @publicKey @invalidBinding } 'Invalid metadata label was accepted.'

    $largest = Protect-ManagementVmHandoff -InputBytes ([byte[]]::new(512KB)) @publicKey @binding
    $largestPlain = Unprotect-ManagementVmHandoff -Payload $largest -Rsa $private @binding
    Assert-HandoffCheck ($largestPlain.Length -eq 512KB) 'The largest valid payload was rejected.'
    foreach ($size in @(0, (512KB + 1))) {
        Assert-HandoffRejected { Protect-ManagementVmHandoff -InputBytes ([byte[]]::new($size)) @publicKey @binding } 'Invalid plaintext size was accepted.'
        Assert-HandoffRejected { Unprotect-ManagementVmHandoff -Payload ([byte[]]::new(284 + $size)) -Rsa $private @binding } 'Invalid envelope size was accepted.'
    }

    $request = @{
        plaintext = [Convert]::ToBase64String($plain)
        modulus = [Convert]::ToBase64String($public.Modulus)
        exponent = [Convert]::ToBase64String($public.Exponent)
        id = $binding.Id; environment = $binding.EnvironmentName; artifact = $binding.Artifact
    } | ConvertTo-Json -Compress
    $reply = Invoke-HandoffEncryptionProcess $request
    Assert-HandoffCheck ($reply.ExitCode -eq 0 -and $reply.Stderr -ceq '' -and $reply.Stdout.Trim() -cmatch '\A[A-Za-z0-9+/]+=*\z') 'Encryption IPC returned an unexpected response.'
    $ipcClear = Unprotect-ManagementVmHandoff -Payload ([Convert]::FromBase64String($reply.Stdout.Trim())) -Rsa $private @binding
    Assert-HandoffCheck ([Convert]::ToHexString($ipcClear) -ceq '00227F80FF') 'Encryption IPC payload did not round trip.'
    foreach ($invalid in @('{}', ('{"artifact":"state/latest.json",' + $request.Substring(1)))) {
        $failed = Invoke-HandoffEncryptionProcess $invalid
        Assert-HandoffCheck ($failed.ExitCode -eq 1 -and $failed.Stdout -ceq '' -and $failed.Stderr.Trim() -ceq 'Management VM handoff encryption failed.') 'Invalid encryption IPC input was accepted or printed.'
    }
} finally {
    $other.Dispose()
    $private.Dispose()
}

'Management VM handoff crypto checks passed.'
