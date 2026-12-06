# Configure the maintenance VM as SYSTEM through Azure Managed Run Command.
# Output contains only configuration results. It contains no credentials or event payloads.
param([string] $AdminUsername)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Disable-BootstrapAdministrator([string] $Name) {
    if ($Name -notmatch '^[A-Za-z][A-Za-z0-9_-]{0,19}$' -or
        $Name -in @('admin', 'administrator', 'defaultaccount', 'guest', 'root', 'wdagutilityaccount')) {
        throw 'A custom bootstrap administrator name is required.'
    }
    $user = Get-LocalUser -Name $Name
    # Azure can rename the built-in administrator (RID 500) to the provisioned name.
    if ($user.Name -ne $Name -or $user.PrincipalSource -ne 'Local' -or
        $user.SID.Value -notmatch '^S-1-5-21-\d+-\d+-\d+-(500|[1-9]\d{3,})$') {
        throw 'The bootstrap administrator must be the provisioned local SAM account.'
    }
    if ($user.Enabled) {
        Disable-LocalUser -SID $user.SID
    }
    if ((Get-LocalUser -SID $user.SID).Enabled) {
        throw 'The bootstrap administrator is still enabled.'
    }
}

$stage = 'privilege'
try {
    $principal = [Security.Principal.WindowsPrincipal]::new(
        [Security.Principal.WindowsIdentity]::GetCurrent()
    )
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Windows management configuration requires administrator privileges.'
    }

    $stage = 'host-time'
    # Entra joined workgroup hosts use the Azure host clock without a public NTP dependency.
    # Preserve the configured time hierarchy on machines joined to Active Directory.
    if ((Get-CimInstance -ClassName Win32_ComputerSystem).PartOfDomain) {
        throw 'The standard host clock configuration requires a non-domain-joined VM.'
    }
    $timeProviders = 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\TimeProviders'
    $hostProvider = Join-Path $timeProviders 'VMICTimeProvider'
    $ntpProvider = Join-Path $timeProviders 'NtpClient'
    $hostEnabled = (Get-ItemProperty -LiteralPath $hostProvider -Name Enabled).Enabled
    $ntpEnabled = (Get-ItemProperty -LiteralPath $ntpProvider -Name Enabled).Enabled
    $providerChanged = $hostEnabled -ne 1 -or $ntpEnabled -ne 0
    if ($providerChanged) {
        Set-ItemProperty -LiteralPath $hostProvider -Name Enabled -Value 1
        Set-ItemProperty -LiteralPath $ntpProvider -Name Enabled -Value 0
    }
    Set-Service -Name W32Time -StartupType Automatic
    Start-Service -Name vmictimesync
    if ($providerChanged -and (Get-Service -Name W32Time).Status -eq 'Running') {
        Restart-Service -Name W32Time
    } else {
        Start-Service -Name W32Time
    }
    $hostTimeObserved = $false
    for ($attempt = 0; $attempt -lt 24; $attempt++) {
        try {
            $timeSource = & "$env:SystemRoot\System32\w32tm.exe" /query /source 2>$null
        } catch {
            $timeSource = $null
        }
        if ($LASTEXITCODE -eq 0 -and ($timeSource -join '').Trim() -eq 'VM IC Time Synchronization Provider') {
            $hostTimeObserved = $true
            break
        }
        if ($attempt -lt 23) { Start-Sleep -Seconds 5 }
    }
    if (-not $hostTimeObserved) {
        throw 'Windows Time did not report the Azure host time provider.'
    }

    $stage = 'logon-audit'
    # Use locale-independent audit subcategory identifiers for Logon and Logoff.
    $auditpol = "$env:SystemRoot\System32\auditpol.exe"
    & $auditpol /set '/subcategory:{0CCE9215-69AE-11D9-BED3-505054503030}' /success:enable /failure:enable | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Logon audit policy could not be set.' }
    & $auditpol /set '/subcategory:{0CCE9216-69AE-11D9-BED3-505054503030}' /success:enable | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Logoff audit policy could not be set.' }

    $stage = 'event-channels'
    $rdpChannel = 'Microsoft-Windows-TerminalServices-LocalSessionManager/Operational'
    $eventLog = Get-WinEvent -ListLog $rdpChannel
    if (-not $eventLog.IsEnabled) {
        $eventLog.IsEnabled = $true
        $eventLog.SaveChanges()
    }
    if (-not (Get-WinEvent -ListLog $rdpChannel).IsEnabled -or
        -not (Get-WinEvent -ListLog Security).IsEnabled -or
        -not (Get-WinEvent -ListLog System).IsEnabled) {
        throw 'A required Windows event channel is disabled.'
    }

    $stage = 'bootstrap-administrator'
    Disable-BootstrapAdministrator -Name $AdminUsername
    Write-Output 'Windows management configuration verified.'
} catch {
    [ordered]@{
        status = 'failed'
        stage = $stage
        code = 'WindowsManagementConfigurationFailed'
    } | ConvertTo-Json -Compress
    exit 1
}
