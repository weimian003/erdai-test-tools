$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
# ASCII JSON also works in Windows PowerShell 5.1 without a UTF-8 BOM.
$appInfo = python -c 'import json; from navdesk import APP_NAME, VERSION; print(json.dumps(dict(name=APP_NAME, version=VERSION)))' | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Cannot read application metadata' }
$dist = "dist/v$($appInfo.version)"
& "$PSScriptRoot/prepare_scripts.ps1"
& "$PSScriptRoot/native/build.cmd"
if ($LASTEXITCODE -ne 0) { throw 'Native recorder build failed' }
python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed' }
python -m PyInstaller --noconfirm --clean --onefile --windowed --name $appInfo.name --distpath $dist --icon assets/app-icon.ico --version-file version_info.txt --add-data 'web;web' --add-data 'assets;assets' --add-data 'scripts;scripts' --add-data 'navdesk/vendor/device_monitor.py;scripts/resources' --add-binary 'native/bin/NavDeskRecorder.exe;native/bin' --add-data 'native/vendor/wcap/LICENSE;native' --add-data 'native/NOTICE.md;native' --exclude-module cv2 --exclude-module pandas --exclude-module openpyxl --exclude-module scipy --exclude-module IPython --exclude-module pytest --exclude-module matplotlib.testing --exclude-module numpy.testing --collect-data matplotlib --hidden-import matplotlib.backends.backend_agg --collect-all webview --hidden-import webview.platforms.edgechromium main.py
if ($LASTEXITCODE -ne 0) { throw 'Executable build failed' }
$executable = Get-Item -LiteralPath "$dist/$($appInfo.name).exe"
if ($executable.VersionInfo.ProductName -ne $appInfo.name -or $executable.VersionInfo.ProductVersion -ne $appInfo.version) {
    throw 'Executable metadata does not match the application'
}
Write-Host "Built: $PSScriptRoot/$dist/$($appInfo.name).exe"
