[CmdletBinding(PositionalBinding = $false)]
param(
    [string]$HostAddress = "scraper",
    [string]$SshUser = "",
    [string]$PrivateKey = "",
    [switch]$Setup,
    [string]$BindAddress = "",
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Options
)
$ErrorActionPreference = 'Stop'
if ($Options) {
    if ($Options.Count -ne 1 -or $Options[0] -ne '--setup') { throw 'Expected --setup or named PowerShell parameters.' }
    $Setup = $true
}
if ($BindAddress -and (-not $Setup -or $BindAddress -notmatch '\A[0-9]{1,3}(\.[0-9]{1,3}){3}\z')) {
    throw 'Use -BindAddress with --setup and a specific IPv4 address.'
}
if ($HostAddress -notmatch '^[A-Za-z0-9][A-Za-z0-9.:-]*$' -or ($SshUser -and $SshUser -notmatch '^[a-z_][a-z0-9_-]*$')) { throw 'Invalid host or user' }
$root = Split-Path -Parent $PSScriptRoot
$sshArgs = @('-o', 'BatchMode=yes')
if ($PrivateKey) { $sshArgs += @('-i', $PrivateKey) }
$destination = if ($SshUser) { "$SshUser@$HostAddress" } else { $HostAddress }
$id = [guid]::NewGuid().ToString('N')
$archive = Join-Path ([System.IO.Path]::GetTempPath()) ("receipt-deploy-" + $id + ".tar")
$remoteDir = "/tmp/receipt-deploy-$id"
$staged = $false
$required = @('config/config.yaml', 'config/bws.json', 'config/bws-google-auth.json')
foreach ($file in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $root $file) -PathType Leaf)) { throw "Missing required runtime configuration: $file" }
}
try {
    Push-Location $root
    try {
        $vendors = @(foreach ($directory in 'config/vendors', 'config/finance_vendors') {
            if (Test-Path -LiteralPath $directory -PathType Container) {
                Get-ChildItem -LiteralPath $directory -Filter '*.yaml' -File | ForEach-Object { "$directory/$($_.Name)" }
            }
        })
        & tar --exclude=__pycache__ --exclude='*.pyc' -cf $archive src config/__init__.py config/loader.py config/config_schema.py @required @vendors requirements.txt deploy/systemd scripts/Setup-Linux.sh scripts/receiptctl.sh
        if ($LASTEXITCODE -ne 0) { throw 'Could not create deployment archive' }
    } finally { Pop-Location }
    & ssh @sshArgs $destination 'id -nG | grep -qw receipt-scraper'
    if ($LASTEXITCODE -ne 0) { throw 'The SSH user is not in the receipt-scraper group. Add the SSH login user to that group on Linux, then reconnect and retry; see Linux deployment documentation.' }
    & ssh @sshArgs $destination "sudo -n -u receipt-scraper test -w /opt/receipt-scraper && sudo -n -u receipt-scraper test -x /opt/receipt-scraper/.venv/bin/python && mkdir -m 700 $remoteDir"
    if ($LASTEXITCODE -ne 0) { throw 'Service account, directory, virtual environment, or staging permissions are unavailable. See Linux deployment documentation.' }
    $staged = $true
    & ssh @sshArgs $destination "chgrp receipt-scraper $remoteDir && chmod 2750 $remoteDir"
    if ($LASTEXITCODE -ne 0) { throw 'Could not configure the transfer directory.' }
    & scp @sshArgs $archive "${destination}:${remoteDir}/app.tar"
    if ($LASTEXITCODE -ne 0) { throw 'Archive transfer failed' }
    & ssh @sshArgs $destination "chmod 640 $remoteDir/app.tar && sudo -n -u receipt-scraper tar -xf $remoteDir/app.tar -C /opt/receipt-scraper && sudo -n -u receipt-scraper chmod 600 /opt/receipt-scraper/config/config.yaml /opt/receipt-scraper/config/bws.json /opt/receipt-scraper/config/bws-google-auth.json && sudo -n -u receipt-scraper /opt/receipt-scraper/.venv/bin/pip install -r /opt/receipt-scraper/requirements.txt && cd /opt/receipt-scraper && sudo -n -u receipt-scraper .venv/bin/python -m src.main validate-config"
    if ($LASTEXITCODE -ne 0) { throw 'Deployment validation failed' }
} finally {
    if ($staged) {
        & ssh @sshArgs $destination "rm -f -- $remoteDir/app.tar && rmdir -- $remoteDir"
        if ($LASTEXITCODE -ne 0) { Write-Warning "Could not clean up the transfer directory at ${destination}:$remoteDir" }
    }
    Remove-Item -LiteralPath $archive -ErrorAction SilentlyContinue
}
if ($Setup) {
    $setupCommand = 'sudo bash /opt/receipt-scraper/scripts/Setup-Linux.sh'
    if ($BindAddress) { $setupCommand += " --bind $BindAddress" }
    & ssh @sshArgs -t $destination $setupCommand
    if ($LASTEXITCODE -ne 0) { throw 'Files were deployed. Linux service setup failed.' }
}
