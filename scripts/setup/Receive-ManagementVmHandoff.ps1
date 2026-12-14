#Requires -Version 7.2
<#
.SYNOPSIS
Receives one encrypted deployment artifact in the DBA's Windows session.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateLength(1, 4)]
    [ValidatePattern('\A[a-z][a-z0-9]*(?:-[a-z0-9]+)*\z')]
    [string] $Environment,

    [Parameter(Mandatory)]
    [ValidateSet('probe', 'params', 'foundation', 'foundry', 'federation', 'public-dns', IgnoreCase = $false)]
    [string] $Artifact,

    [ValidateNotNullOrEmpty()]
    [string] $PythonExecutable = 'python',

    [ValidateRange(1, 600)]
    [int] $TimeoutSeconds = 300
)

$ErrorActionPreference = 'Stop'

function Read-HandoffBytes {
    param(
        [IO.Stream] $Stream,
        [byte[]] $Buffer,
        [Threading.CancellationToken] $CancellationToken
    )

    $offset = 0
    while ($offset -lt $Buffer.Length) {
        $read = $Stream.ReadAsync($Buffer, $offset, $Buffer.Length - $offset, $CancellationToken)
        $count = $read.WaitAsync($CancellationToken).GetAwaiter().GetResult()
        if ($count -eq 0) {
            throw 'The handoff frame ended early.'
        }
        $offset += $count
    }
}

$identity = $null
$rsa = $null
$pipe = $null
$deadline = $null
$importProcess = $null
$plaintext = $null
$imported = $false
$exitStatus = 0

try {
    if (-not $IsWindows) {
        throw 'A Windows receiver is required.'
    }

    . (Join-Path $PSScriptRoot 'management-vm-handoff-crypto.ps1')
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $systemSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
    $networkSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-2')
    if ($null -eq $identity.User -or $identity.User.Equals($systemSid)) {
        throw 'Start the receiver from the DBA Windows session.'
    }

    $id = [guid]::NewGuid().ToString('N')
    $pipeName = 'egakumi-handoff-' + $id
    $security = [IO.Pipes.PipeSecurity]::new()
    $security.SetOwner($identity.User)
    $security.SetAccessRuleProtection($true, $false)
    $rights = [IO.Pipes.PipeAccessRights]::FullControl
    $security.AddAccessRule([IO.Pipes.PipeAccessRule]::new($networkSid, $rights, 'Deny'))
    $security.AddAccessRule([IO.Pipes.PipeAccessRule]::new($identity.User, $rights, 'Allow'))
    $security.AddAccessRule([IO.Pipes.PipeAccessRule]::new($systemSid, $rights, 'Allow'))
    $pipe = [IO.Pipes.NamedPipeServerStreamAcl]::Create(
        $pipeName, [IO.Pipes.PipeDirection]::InOut, 1, [IO.Pipes.PipeTransmissionMode]::Byte,
        [IO.Pipes.PipeOptions]::Asynchronous, 0, 0, $security, [IO.HandleInheritability]::None,
        [IO.Pipes.PipeAccessRights]0
    )

    $rsa = [Security.Cryptography.RSA]::Create()
    $rsa.KeySize = 2048
    $publicKey = $rsa.ExportParameters($false)
    $invitation = [ordered]@{
        id = $id
        artifact = $Artifact
        modulus = [Convert]::ToBase64String($publicKey.Modulus)
        exponent = [Convert]::ToBase64String($publicKey.Exponent)
    } | ConvertTo-Json -Compress

    $deadline = [Threading.CancellationTokenSource]::new([TimeSpan]::FromSeconds($TimeoutSeconds))
    $token = $deadline.Token
    Write-Output ([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($invitation)))
    [void]$pipe.WaitForConnectionAsync($token).WaitAsync($token).GetAwaiter().GetResult()

    $lengthField = [byte[]]::new(4)
    Read-HandoffBytes -Stream $pipe -Buffer $lengthField -CancellationToken $token
    if (-not [BitConverter]::IsLittleEndian) {
        [Array]::Reverse($lengthField)
    }
    $payloadLength = [BitConverter]::ToUInt32($lengthField, 0)
    if ($payloadLength -lt 285 -or $payloadLength -gt (512KB + 284)) {
        throw 'The handoff frame length is invalid.'
    }
    $payload = [byte[]]::new($payloadLength)
    Read-HandoffBytes -Stream $pipe -Buffer $payload -CancellationToken $token
    $plaintext = [byte[]](Unprotect-ManagementVmHandoff -Payload $payload -Rsa $rsa `
        -Id $id -EnvironmentName $Environment -Artifact $Artifact)

    if ($Artifact -ceq 'probe') {
        if (-not [string]::Equals([Text.Encoding]::UTF8.GetString($plaintext), '{"handoffProbe":true}', [StringComparison]::Ordinal)) {
            throw 'The handoff probe data is invalid.'
        }
        $successMessage = 'Handoff probe completed.'
    } else {
        $startInfo = [Diagnostics.ProcessStartInfo]::new()
        $startInfo.FileName = $PythonExecutable
        $startInfo.WorkingDirectory = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
        $startInfo.UseShellExecute = $false
        $startInfo.CreateNoWindow = $true
        $startInfo.RedirectStandardInput = $true
        $startInfo.RedirectStandardOutput = $true
        $startInfo.RedirectStandardError = $true
        $startInfo.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
        $fileHelper = Join-Path $PSScriptRoot 'management_vm_handoff_files.py'
        foreach ($argument in @('-I', '-B', $fileHelper, 'import', '--environment', $Environment, '--artifact', $Artifact)) {
            $startInfo.ArgumentList.Add($argument)
        }

        $token.ThrowIfCancellationRequested()
        $importProcess = [Diagnostics.Process]::Start($startInfo)
        if ($null -eq $importProcess) {
            throw 'The protected handoff importer could not start.'
        }
        $discardOutput = $importProcess.StandardOutput.BaseStream.CopyToAsync([IO.Stream]::Null, $token)
        $discardError = $importProcess.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null, $token)
        [void]$importProcess.StandardInput.WriteLineAsync([Convert]::ToBase64String($plaintext)).WaitAsync($token).GetAwaiter().GetResult()
        [void]$importProcess.StandardInput.FlushAsync().WaitAsync($token).GetAwaiter().GetResult()
        $importProcess.StandardInput.Close()
        [void]$importProcess.WaitForExitAsync($token).GetAwaiter().GetResult()
        [void]$discardOutput.WaitAsync($token).GetAwaiter().GetResult()
        [void]$discardError.WaitAsync($token).GetAwaiter().GetResult()
        if ($importProcess.ExitCode -ne 0) {
            throw 'The protected handoff importer rejected the artifact.'
        }
        $imported = $true
        $successMessage = 'Handoff artifact saved.'
    }

    $acknowledgement = [byte[]]@(1)
    [void]$pipe.WriteAsync($acknowledgement, 0, $acknowledgement.Length, $token).WaitAsync($token).GetAwaiter().GetResult()
    Write-Output $successMessage
} catch {
    $exitStatus = 1
    if ($imported) {
        [Console]::Error.WriteLine('Handoff artifact saved, but acknowledgement could not be sent.')
    } else {
        [Console]::Error.WriteLine('Handoff was not confirmed. Check the protected destination before retrying.')
    }
} finally {
    if ($null -ne $plaintext) {
        [Array]::Clear($plaintext, 0, $plaintext.Length)
    }
    if ($null -ne $importProcess) {
        try {
            if (-not $importProcess.HasExited) {
                $importProcess.Kill($true)
            }
        } catch {
            # The process can exit while it is being stopped.
        }
        $importProcess.Dispose()
    }
    if ($null -ne $pipe) {
        $pipe.Dispose()
    }
    if ($null -ne $rsa) {
        $rsa.Dispose()
    }
    if ($null -ne $deadline) {
        $deadline.Dispose()
    }
    if ($null -ne $identity) {
        $identity.Dispose()
    }
}

exit $exitStatus
