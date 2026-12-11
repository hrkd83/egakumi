#Requires -Version 7.2

$ErrorActionPreference = 'Stop'
if (-not $IsWindows) {
    Write-Output 'Skipped Windows management VM handoff probe.'
    return
}

$setup = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../scripts/setup'))
. (Join-Path $setup 'management-vm-handoff-crypto.ps1')

function Test-HandoffProbe {
    param([string] $Payload, [bool] $ShouldAcknowledge)

    $start = [Diagnostics.ProcessStartInfo]::new([Environment]::ProcessPath)
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $receiver = Join-Path $setup 'Receive-ManagementVmHandoff.ps1'
    # A probe must work without a runnable Python executable.
    $unusedPython = Join-Path $setup 'synthetic-probe-must-not-run.exe'
    foreach ($argument in @('-NoProfile', '-NonInteractive', '-File', $receiver,
            '-Environment', 'synt', '-Artifact', 'probe', '-PythonExecutable', $unusedPython, '-TimeoutSeconds', '15')) {
        $start.ArgumentList.Add($argument)
    }

    $limit = [TimeSpan]::FromSeconds(20)
    $process = [Diagnostics.Process]::Start($start)
    $client = $null
    try {
        $line = $process.StandardOutput.ReadLineAsync().WaitAsync($limit).GetAwaiter().GetResult()
        $invitation = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line)) | ConvertFrom-Json -AsHashtable
        if (($invitation.Keys | Sort-Object) -join ',' -cne 'artifact,exponent,id,modulus' -or $invitation.artifact -cne 'probe') {
            throw 'Unexpected probe invitation.'
        }

        $key = @{
            PublicModulus = [Convert]::FromBase64String($invitation.modulus)
            PublicExponent = [Convert]::FromBase64String($invitation.exponent)
        }
        $frame = Protect-ManagementVmHandoff -InputBytes ([Text.Encoding]::UTF8.GetBytes($Payload)) @key `
            -Id $invitation.id -EnvironmentName 'synt' -Artifact 'probe'
        $client = [IO.Pipes.NamedPipeClientStream]::new('.', "egakumi-handoff-$($invitation.id)",
            [IO.Pipes.PipeDirection]::InOut, [IO.Pipes.PipeOptions]::Asynchronous,
            [Security.Principal.TokenImpersonationLevel]::Anonymous)
        $client.Connect(5000)
        $header = [BitConverter]::GetBytes([int]$frame.Length)
        [void]$client.WriteAsync($header, 0, $header.Length).WaitAsync($limit).GetAwaiter().GetResult()
        [void]$client.WriteAsync($frame, 0, $frame.Length).WaitAsync($limit).GetAwaiter().GetResult()
        $ack = [byte[]]::new(1)
        $received = $client.ReadAsync($ack, 0, 1).WaitAsync($limit).GetAwaiter().GetResult()
        if (-not $process.WaitForExit(20000)) {
            throw 'Probe receiver did not finish.'
        }
        $stdout = $process.StandardOutput.ReadToEnd().Trim()
        $stderr = $process.StandardError.ReadToEnd().Trim()
        if ($ShouldAcknowledge) {
            if ($received -ne 1 -or $ack[0] -ne 1 -or $process.ExitCode -ne 0 -or
                $stdout -cne 'Handoff probe completed.' -or $stderr) {
                throw 'Valid probe was not acknowledged.'
            }
        } elseif ($received -ne 0 -or $process.ExitCode -ne 1 -or $stdout -or
            $stderr -cne 'Handoff was not confirmed. Check the protected destination before retrying.') {
            throw 'Alternate bytes were accepted as a probe.'
        }
    } finally {
        if ($null -ne $client) { $client.Dispose() }
        if (-not $process.HasExited) { $process.Kill($true) }
        $process.Dispose()
    }
}

Test-HandoffProbe -Payload '{"handoffProbe":true}' -ShouldAcknowledge $true
Test-HandoffProbe -Payload ('{"handoffProbe":true}' + "`n") -ShouldAcknowledge $false
Write-Output 'Management VM handoff receiver probe tests passed.'
