param([switch]$SkipAppBuild)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (-not $SkipAppBuild) {
    & "$PSScriptRoot/build.ps1"
}
$app = Get-Item -LiteralPath 'dist/v1.2.0/二代测试工具.exe'
if ($app.VersionInfo.ProductName -ne '二代测试工具' -or $app.VersionInfo.ProductVersion -ne '1.2.0') {
    throw 'Application name or version metadata does not match the installer'
}

$compilerRoot = Join-Path $PSScriptRoot 'build-tools/nsis-3.0.4.1'
$compiler = Join-Path $compilerRoot 'Bin/makensis.exe'
if (-not (Test-Path -LiteralPath $compiler)) {
    $archive = Join-Path $PSScriptRoot 'build-tools/downloads/nsis-3.0.4.1.7z'
    New-Item -ItemType Directory -Path (Split-Path -Parent $archive), $compilerRoot -Force | Out-Null
    if (-not (Test-Path -LiteralPath $archive)) {
        Invoke-WebRequest -Uri 'https://github.com/electron-userland/electron-builder-binaries/releases/download/nsis-3.0.4.1/nsis-3.0.4.1.7z' -OutFile $archive
    }
    $hash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
    if ($hash -ne '9877DF902530F96357D13A7A31AE2B9DF67F48B11FFC9A1700A7C961574EC5FA') {
        throw 'Portable NSIS compiler checksum mismatch'
    }
    tar.exe -xf $archive -C $compilerRoot
    if ($LASTEXITCODE -ne 0) { throw 'Portable NSIS compiler extraction failed' }
}

$runtime = Join-Path $PSScriptRoot 'installer/vendor/MicrosoftEdgeWebView2RuntimeInstallerX64.exe'
if (-not (Test-Path -LiteralPath $runtime)) {
    New-Item -ItemType Directory -Path (Split-Path -Parent $runtime) -Force | Out-Null
    Invoke-WebRequest -Uri 'https://go.microsoft.com/fwlink/p/?LinkId=2124701' -OutFile $runtime
}
$signature = Get-AuthenticodeSignature -LiteralPath $runtime
if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') {
    throw 'WebView2 runtime publisher signature verification failed'
}
python -B tools/collect_licenses.py
if ($LASTEXITCODE -ne 0) { throw 'Dependency license collection failed' }
Copy-Item -LiteralPath (Join-Path $compilerRoot 'COPYING') -Destination 'licenses/nsis.txt' -Force
New-Item -ItemType Directory -Path 'dist/installer' -Force | Out-Null
& $compiler /NOCD /INPUTCHARSET UTF8 /V3 'installer/setup.nsi'
if ($LASTEXITCODE -ne 0) { throw 'Installer build failed' }
Write-Host "Built: $PSScriptRoot/dist/installer/ErDaiTestTools-1.2.0-Setup.exe"
