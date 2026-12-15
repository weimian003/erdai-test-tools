$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$appInfo = python -c 'import json; from navdesk import APP_NAME, VERSION; print(json.dumps(dict(name=APP_NAME, version=VERSION)))' | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Cannot read application metadata' }
$env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = '--remote-debugging-port=9335'
$env:LOCALAPPDATA = Join-Path $root 'qa-output/native-profile'
$process = Start-Process -FilePath (Join-Path $root "dist/v$($appInfo.version)/$($appInfo.name).exe") -WorkingDirectory $root -WindowStyle Hidden -PassThru
Write-Output "Native QA process: $($process.Id)"
