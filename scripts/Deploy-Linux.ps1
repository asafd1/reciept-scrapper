param(
    [string]$HostAddress = "scraper",
    [string]$SshUser = "",
    [string]$PrivateKey = ""
)
$ErrorActionPreference = 'Stop'
if ($HostAddress -notmatch '^[A-Za-z0-9][A-Za-z0-9.:-]*$' -or ($SshUser -and $SshUser -notmatch '^[a-z_][a-z0-9_-]*$')) { throw 'Invalid host or user' }
$root = Split-Path -Parent $PSScriptRoot
$sshArgs = @('-o', 'BatchMode=yes')
if ($PrivateKey) { $sshArgs += @('-i', $PrivateKey) }
$destination = if ($SshUser) { "$SshUser@$HostAddress" } else { $HostAddress }
$id = [guid]::NewGuid().ToString('N')
$archive = Join-Path ([System.IO.Path]::GetTempPath()) ("receipt-deploy-" + $id + ".tar")
$remoteDir = "/tmp/receipt-deploy-$id"
$required = @('config/config.yaml', 'config/bws.json', 'config/bws-google-auth.json')
foreach ($file in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $root $file) -PathType Leaf)) { throw "Missing required runtime configuration: $file" }
}
try {
    Push-Location $root
    try {
        $vendors = @(Get-ChildItem -LiteralPath 'config/vendors' -Filter '*.yaml' -File | ForEach-Object { "config/vendors/$($_.Name)" })
        & tar --exclude=__pycache__ --exclude='*.pyc' -cf $archive src config/__init__.py config/loader.py config/config_schema.py @required @vendors requirements.txt deploy/systemd scripts/Setup-BillDashboard.sh scripts/receiptctl.sh
        if ($LASTEXITCODE -ne 0) { throw 'Could not create deployment archive' }
    } finally { Pop-Location }
    & ssh @sshArgs $destination 'id -nG | grep -qw receipt-scraper'
    if ($LASTEXITCODE -ne 0) { throw 'The SSH user is not in the receipt-scraper group. Add the SSH login user to that group on Linux, then reconnect and retry; see Linux deployment documentation.' }
    & ssh @sshArgs $destination "sudo -n -u receipt-scraper test -w /opt/receipt-scraper && sudo -n -u receipt-scraper test -x /opt/receipt-scraper/.venv/bin/python && systemctl cat receipt-scraper.service >/dev/null && mkdir -m 700 $remoteDir && chgrp receipt-scraper $remoteDir && chmod 2750 $remoteDir"
    if ($LASTEXITCODE -ne 0) { throw 'Service account, directory, virtual environment, service, or staging permissions are unavailable; see Linux deployment documentation.' }
    & scp @sshArgs $archive "${destination}:${remoteDir}/app.tar"
    if ($LASTEXITCODE -ne 0) { throw 'Archive transfer failed' }
    & ssh @sshArgs $destination "chmod 640 $remoteDir/app.tar && sudo -n -u receipt-scraper tar -xf $remoteDir/app.tar -C /opt/receipt-scraper && sudo -n -u receipt-scraper chmod 600 /opt/receipt-scraper/config/config.yaml /opt/receipt-scraper/config/bws.json /opt/receipt-scraper/config/bws-google-auth.json && sudo -n -u receipt-scraper /opt/receipt-scraper/.venv/bin/pip install -r /opt/receipt-scraper/requirements.txt && cd /opt/receipt-scraper && sudo -n -u receipt-scraper .venv/bin/python -m src.main validate-config"
    if ($LASTEXITCODE -ne 0) { throw 'Deployment validation failed' }
} finally {
    & ssh @sshArgs $destination "rm -rf -- $remoteDir" 2>$null
    Remove-Item -LiteralPath $archive -ErrorAction SilentlyContinue
}
