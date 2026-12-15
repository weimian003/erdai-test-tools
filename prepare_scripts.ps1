$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$required = @(
    'scripts/navigation/goal_accuracy_test.py',
    'scripts/cruise/goal_accuracy.sh',
    'scripts/cruise/path_deviation.sh',
    'scripts/resources/navdesk_recording_check.py',
    'web/vendor/xterm.js',
    'web/vendor/xterm.css',
    'web/vendor/addon-fit.js',
    'web/vendor/XTERM-LICENSE.txt',
    'web/vendor/XTERM-FIT-LICENSE.txt'
)
foreach ($relative in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $root $relative) -PathType Leaf)) {
        throw "Required test script is missing: $relative. Restore it from this repository before building."
    }
}
Write-Host 'Bundled test scripts are ready.'
