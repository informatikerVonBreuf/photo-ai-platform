# Export a Windows-trusted root certificate (public part only) as PEM into
# infra/certs/, for containers behind a TLS-inspecting antivirus or proxy.
# Usage: powershell scripts/export_local_root_ca.ps1 "Avast Web/Mail Shield Root"
param(
    [Parameter(Mandatory = $true)][string]$SubjectContains,
    [string]$FileName = "local-root.pem"
)

$cert = Get-ChildItem Cert:\LocalMachine\Root, Cert:\CurrentUser\Root |
    Where-Object { $_.Subject -like "*$SubjectContains*" } |
    Select-Object -First 1
if ($null -eq $cert) {
    Write-Error "No trusted root certificate matches '$SubjectContains'"
    exit 1
}

$dir = Join-Path $PSScriptRoot "..\infra\certs"
New-Item -ItemType Directory -Force $dir | Out-Null
$b64 = [Convert]::ToBase64String($cert.RawData, 'InsertLineBreaks') -replace "`r", ""
$pem = "-----BEGIN CERTIFICATE-----`n$b64`n-----END CERTIFICATE-----`n"
[IO.File]::WriteAllText((Join-Path $dir $FileName), $pem, [Text.Encoding]::ASCII)
Write-Output "Exported '$($cert.Subject)' (expires $($cert.NotAfter)) to infra/certs/$FileName"
