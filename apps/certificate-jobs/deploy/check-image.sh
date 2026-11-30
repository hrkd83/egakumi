# Azure identity and certificate inputs are excluded from this offline test.
docker run --rm --network none --entrypoint /usr/bin/pwsh "$image" -NoLogo -NoProfile -NonInteractive -Command '
    $ErrorActionPreference="Stop"
    if ((id -u) -ne "10001" -or $PSVersionTable.PSVersion.ToString() -ne "7.6.7") { exit 1 }
    $env:POSHACME_PLUGINS = "/app/posh-acme-plugins"
    Import-Module Posh-ACME -RequiredVersion 4.34.0
    if (@(Get-PAPlugin -Plugin EgakumiAzureDns).Count -ne 1) { exit 1 }
    foreach ($path in (Get-ChildItem /app/*.ps1,/app/posh-acme-plugins/*.ps1)) {
        $tokens=$null; $errors=$null
        $null=[System.Management.Automation.Language.Parser]::ParseFile($path.FullName,[ref]$tokens,[ref]$errors)
        if ($errors.Count -ne 0) { exit 1 }
    }
' >"$work/startup-check.log" 2>&1
