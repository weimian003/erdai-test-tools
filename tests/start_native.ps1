$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = '--remote-debugging-port=9335'
$env:LOCALAPPDATA = Join-Path $root 'qa-output/native-profile'
$process = Start-Process -FilePath (Join-Path $root 'dist/v1.2.0/二代测试工具.exe') -WorkingDirectory $root -WindowStyle Hidden -PassThru
Write-Output "Native QA process: $($process.Id)"
