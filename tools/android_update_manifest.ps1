param(
    [Parameter(Mandatory = $true)][string]$Apk,
    [Parameter(Mandatory = $true)][string]$PreviousApk,
    [Parameter(Mandatory = $true)][ValidatePattern('^[A-Za-z0-9._-]+$')][string]$ReleaseTag,
    [string]$AndroidSdk = $env:ANDROID_HOME,
    [hashtable]$AbiApks = @{},
    [switch]$Mandatory
)

$ErrorActionPreference = 'Stop'
if (-not $AndroidSdk) {
    $AndroidSdk = Join-Path $env:LOCALAPPDATA 'Android\sdk'
}
$buildTools = Get-ChildItem -LiteralPath (Join-Path $AndroidSdk 'build-tools') -Directory |
    Where-Object {
        $_.Name -match '^\d+\.\d+\.\d+$' -and
        (Test-Path -LiteralPath (Join-Path $_.FullName 'aapt.exe')) -and
        (Test-Path -LiteralPath (Join-Path $_.FullName 'apksigner.bat'))
    } |
    Sort-Object { [version]$_.Name } -Descending |
    Select-Object -First 1
if (-not $buildTools) {
    throw 'Android SDK Build Tools (aapt and apksigner) are required.'
}
$aapt = Join-Path $buildTools.FullName 'aapt.exe'
$signer = Join-Path $buildTools.FullName 'apksigner.bat'

function Get-ApkInfo($path) {
    $lines = & $aapt dump badging $path
    if ($LASTEXITCODE -ne 0) {
        throw "Android manifest could not be read: $path"
    }
    $packageLine = $lines | Where-Object { $_.StartsWith('package:') } | Select-Object -First 1
    if ($packageLine -notmatch "name='(?<package>[^']+)'\s+versionCode='(?<build>\d+)'\s+versionName='(?<version>[^']+)'") {
        throw "APK version could not be read: $path"
    }
    $info = @{ Package = $Matches.package; Build = [long]$Matches.build; Version = $Matches.version }
    $info.Abis = @($lines | Where-Object { $_ -like 'native-code:*' } |
        ForEach-Object { [regex]::Matches($_, "'([^']+)'") } |
        ForEach-Object { $_.Groups[1].Value })
    $signing = & $signer verify --print-certs $path
    if ($LASTEXITCODE -ne 0) {
        throw "APK signature could not be verified: $path. Check JAVA_HOME and apksigner. $($signing -join ' ')"
    }
    $info.Sha256Signers = @($signing | ForEach-Object {
        if ($_ -match '^(?:V\d+(?:\.\d+)? )?Signer(?: #\d+)?(?:[: ])+certificate SHA-256 digest: ([a-fA-F0-9]{64})$') {
            $Matches[1].ToLowerInvariant()
        }
    } | Sort-Object -Unique)
    if (-not $info.Sha256Signers.Count) {
        throw "No APK signing certificates were found: $path"
    }
    return $info
}

$newFile = Get-Item -LiteralPath $Apk
$oldFile = Get-Item -LiteralPath $PreviousApk
$current = Get-ApkInfo $newFile.FullName
$previous = Get-ApkInfo $oldFile.FullName
if ($current.Package -ne 'com.alpziraat.alp_ziraat_mobile' -or $current.Package -ne $previous.Package) {
    throw 'APK package names do not match the installed app.'
}
if ($current.Build -le $previous.Build -or $current.Build -gt 2100000000) {
    throw 'New APK versionCode must be greater than the previously distributed one.'
}
if (($current.Sha256Signers -join ',') -ne ($previous.Sha256Signers -join ',')) {
    throw 'Signing certificates differ. Do not ask users to uninstall the existing app.'
}
if ($current.Version -notmatch '^\d{1,9}(\.\d{1,9}){0,3}$' -or $newFile.Length -gt 256MB) {
    throw 'The version name or APK size is outside the updater contract.'
}

$assetName = "ALP_Ziraat_Suru_Takip_Mobil_v$($current.Version)_$($current.Build).apk"
$manifest = [ordered]@{
    version = $current.Version
    build = $current.Build
    size = $newFile.Length
    sha256 = (Get-FileHash -LiteralPath $newFile.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    url = "https://github.com/malp03/alp-hayvan-takip-api/releases/download/$ReleaseTag/$assetName"
}
if ($Mandatory) { $manifest.mandatory = $true }
if ($AbiApks.Count) {
    $variants = [ordered]@{}
    foreach ($abi in ($AbiApks.Keys | Sort-Object)) {
        if ($abi -notin @('arm64-v8a', 'armeabi-v7a', 'x86_64')) {
            throw "Unsupported APK ABI: $abi"
        }
        $file = Get-Item -LiteralPath $AbiApks[$abi]
        $info = Get-ApkInfo $file.FullName
        if ($info.Package -ne $current.Package -or $info.Build -ne $current.Build -or
            $info.Version -ne $current.Version -or $info.Abis.Count -ne 1 -or $info.Abis[0] -ne $abi -or
            ($info.Sha256Signers -join ',') -ne ($current.Sha256Signers -join ',') -or $file.Length -gt 256MB) {
            throw "ABI APK does not match release, signing certificate, or architecture: $abi"
        }
        $abiName = "ALP_Ziraat_Suru_Takip_Mobil_v$($current.Version)_$($current.Build)_$abi.apk"
        if ($file.Name -ne $abiName) { throw "Name the ABI APK $abiName before publishing." }
        $variants[$abi] = [ordered]@{
            size = $file.Length
            sha256 = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
            url = "https://github.com/malp03/alp-hayvan-takip-api/releases/download/$ReleaseTag/$abiName"
        }
    }
    $manifest.variants = $variants
}
$manifest | ConvertTo-Json -Compress -Depth 5
