param(
    [Parameter(Mandatory)][string] $Runtime,
    [Parameter(Mandatory)][string] $DataDirectory,
    [Parameter(Mandatory)][string] $Codex,
    [string] $Python,
    [ValidateSet('earnings-regular-v2', 'market-and-earnings-v3')][string] $EntryPolicy,
    [ValidateSet('monitor', 'research', 'trade')][string] $Intraday,
    [switch] $Extended,
    [switch] $Diagnostic
)

$ErrorActionPreference = 'Stop'
$Runtime = (Resolve-Path -LiteralPath $Runtime).Path
$DataDirectory = (Resolve-Path -LiteralPath $DataDirectory).Path
$Codex = (Resolve-Path -LiteralPath $Codex).Path
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
if (-not $Python) { $Python = Join-Path $Runtime '.venv\Scripts\pythonw.exe' }
$workerPython = (Resolve-Path -LiteralPath $Python).Path
$launcher = Join-Path $Runtime 'scripts\serve_background.py'
foreach ($path in @($workerPython, $launcher)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing worker runtime file: $path" }
}
$name = if ($Diagnostic) { 'Portfolio Desk Scheduled Verification' } else { 'Portfolio Desk Background' }
$args = '-I "{0}" --data-dir "{1}" --codex "{2}" serve' -f $launcher, $DataDirectory, $Codex
$start = (Get-Date).AddMinutes(1)
if ($Diagnostic) {
    if ($EntryPolicy -or $Intraday -or $Extended) { throw 'Diagnostic scheduling cannot activate production entries or intraday monitoring.' }
    $args += ' --diagnostics-only --duration 540'
    $triggers = @(New-ScheduledTaskTrigger -Once -At $start)
} else {
    if ($EntryPolicy) { $args += ' --entry-policy ' + $EntryPolicy }
    if ($Intraday) {
        if ($Intraday -eq 'trade' -and $EntryPolicy -ne 'market-and-earnings-v3') { throw 'Intraday entries need the reviewed broad entry policy.' }
        $args += ' --intraday ' + $Intraday.ToLowerInvariant()
    }
    if ($Extended) {
        if (-not $Intraday) { throw 'Extended monitoring requires an intraday mode.' }
        $args += ' --extended'
    }
    $triggers = @(New-ScheduledTaskTrigger -AtLogOn -User $currentUser)
    $triggers += New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Minutes 2)
}
$action = New-ScheduledTaskAction -Execute $workerPython -Argument $args -WorkingDirectory $Runtime
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
$principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Force | Out-Null
Get-ScheduledTaskInfo -TaskName $name | Select-Object TaskName, NextRunTime, LastTaskResult
