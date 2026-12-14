# Windows PowerShell 5.1 or PowerShell 7. Run under your existing execution policy.
[CmdletBinding()]
param(
    [string]$Destination = $PSScriptRoot,
    [switch]$Offline,
    [switch]$Live
)

$ErrorActionPreference = 'Stop'
$script = Join-Path $PSScriptRoot 'scripts/desktop_setup.py'
$arguments = @($script, '--destination', $Destination)
if ($Offline) { $arguments += '--offline' }
if ($Live) { $arguments += '--live' }

if (Get-Command py.exe -ErrorAction SilentlyContinue) {
    & py.exe -3 @arguments
    exit $LASTEXITCODE
}
if (Get-Command python.exe -ErrorAction SilentlyContinue) {
    & python.exe @arguments
    exit $LASTEXITCODE
}
throw 'Install Python 3.11 or later for the current Windows user and reopen PowerShell.'
