param(
    [string]$PostgresRoot = $env:PGROOT,
    [string]$SourceDirectory = (Join-Path $PSScriptRoot '..\.tools\pgvector-0.8.7'),
    [switch]$CheckOnly
)

$ErrorActionPreference = 'Stop'
if ([string]::IsNullOrWhiteSpace($PostgresRoot)) {
    throw 'Specify the PostgreSQL installation directory with -PostgresRoot or set PGROOT.'
}
$pgRoot = (Resolve-Path -LiteralPath $PostgresRoot).ProviderPath
$sourceRoot = (Resolve-Path -LiteralPath $SourceDirectory).ProviderPath
foreach ($relative in @('bin\postgres.exe', 'include\server\postgres.h', 'lib\postgres.lib')) {
    if (-not (Test-Path -LiteralPath (Join-Path $pgRoot $relative) -PathType Leaf)) {
        throw "Invalid PostgreSQL installation: missing $relative"
    }
}
foreach ($relative in @('vector.dll', 'vector.control', 'sql\vector--0.8.7.sql')) {
    if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot $relative) -PathType Leaf)) {
        throw "Build output missing: $relative"
    }
}
if ((Get-Content -LiteralPath (Join-Path $sourceRoot 'vector.control') -Raw) -notmatch "default_version\s*=\s*'0\.8\.7'") {
    throw 'Unexpected pgvector source version.'
}

# Validate all destinations before writing. Existing differing files are never overwritten.
$plan = @(
    [pscustomobject]@{ Source = (Join-Path $sourceRoot 'vector.dll'); Destination = (Join-Path $pgRoot 'lib\vector.dll') },
    [pscustomobject]@{ Source = (Join-Path $sourceRoot 'vector.control'); Destination = (Join-Path $pgRoot 'share\extension\vector.control') }
)
foreach ($file in (Get-ChildItem -LiteralPath (Join-Path $sourceRoot 'sql') -File -Filter 'vector--*.sql')) {
    $plan += [pscustomobject]@{ Source = $file.FullName; Destination = (Join-Path $pgRoot ('share\extension\' + $file.Name)) }
}
foreach ($name in @('halfvec.h', 'sparsevec.h', 'vector.h')) {
    $plan += [pscustomobject]@{ Source = (Join-Path $sourceRoot ('src\' + $name)); Destination = (Join-Path $pgRoot ('include\server\extension\vector\' + $name)) }
}
foreach ($item in $plan) {
    if (-not (Test-Path -LiteralPath $item.Source -PathType Leaf)) {
        throw "Missing source file: $($item.Source)"
    }
    if (Test-Path -LiteralPath $item.Destination) {
        if ((Get-FileHash -LiteralPath $item.Source -Algorithm SHA256).Hash -ne (Get-FileHash -LiteralPath $item.Destination -Algorithm SHA256).Hash) {
            throw "Existing different file; refusing overwrite: $($item.Destination)"
        }
    }
}
Write-Output "PGVECTOR_INSTALL_PLAN_OK: $($plan.Count) files, version 0.8.7"
if ($CheckOnly) {
    Write-Output 'CHECK_ONLY: No files copied and no database changes made.'
    exit 0
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Open PowerShell as Administrator, then run this script again.'
}
foreach ($item in $plan) {
    if (-not (Test-Path -LiteralPath $item.Destination)) {
        $directory = Split-Path -Parent $item.Destination
        if (-not (Test-Path -LiteralPath $directory)) {
            New-Item -ItemType Directory -Path $directory -Force | Out-Null
        }
        Copy-Item -LiteralPath $item.Source -Destination $item.Destination
    }
    if ((Get-FileHash -LiteralPath $item.Source -Algorithm SHA256).Hash -ne (Get-FileHash -LiteralPath $item.Destination -Algorithm SHA256).Hash) {
        throw "Installed file verification failed: $($item.Destination)"
    }
}
Write-Output 'PGVECTOR_FILES_INSTALLED: 0.8.7. Enable vector in the target database using a PostgreSQL superuser.'
Write-Output 'This script does not modify database roles, business tables, or database records.'
