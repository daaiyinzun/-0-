[CmdletBinding()]
param(
    [switch]$EnableWatch,
    [ValidateRange(5, 3600)]
    [int]$IntervalSeconds = 15
)

$ErrorActionPreference = 'Stop'
$DataRoot = Join-Path $env:LOCALAPPDATA 'CodexThreadDoctor'
$InstallDir = Join-Path $DataRoot 'bin'
$TaskName = 'Codex Thread Doctor Watch'
$ExeSource = Join-Path $PSScriptRoot '双端对话记录修复器-0.4.0.exe'
$LegacyExeSource = Join-Path $PSScriptRoot 'codex-thread-doctor.exe'
$CliSource = Join-Path $PSScriptRoot 'codex-thread-doctor-cli.exe'
$PySource = Join-Path $PSScriptRoot 'codex_thread_doctor.py'

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

if (Test-Path -LiteralPath $ExeSource) {
    $Target = Join-Path $InstallDir 'codex-thread-doctor.exe'
    Copy-Item -LiteralPath $ExeSource -Destination $Target -Force
    $Program = $Target
    $WatchArguments = '--watch --interval {0}' -f $IntervalSeconds
}
elseif (Test-Path -LiteralPath $LegacyExeSource) {
    $Target = Join-Path $InstallDir 'codex-thread-doctor.exe'
    Copy-Item -LiteralPath $LegacyExeSource -Destination $Target -Force
    $Program = $Target
    $WatchArguments = '--watch --interval {0}' -f $IntervalSeconds
}
elseif (Test-Path -LiteralPath $CliSource) {
    $Target = Join-Path $InstallDir 'codex-thread-doctor-cli.exe'
    Copy-Item -LiteralPath $CliSource -Destination $Target -Force
    $Program = $Target
    $WatchArguments = 'watch --apply --interval {0}' -f $IntervalSeconds
}
elseif (Test-Path -LiteralPath $PySource) {
    $Target = Join-Path $InstallDir 'codex_thread_doctor.py'
    Copy-Item -LiteralPath $PySource -Destination $Target -Force
    $PythonCommand = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if (-not $PythonCommand) {
        $PythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
    }
    if (-not $PythonCommand) {
        throw 'Python was not found. Use codex-thread-doctor.exe from a Release instead.'
    }
    $Program = $PythonCommand.Source
    $WatchArguments = [char]34 + $Target + [char]34 + ' watch --apply --interval ' + $IntervalSeconds
}
else {
    throw 'Neither codex-thread-doctor.exe nor codex_thread_doctor.py was found in this directory.'
}

Write-Output "Installed: $Target"

if (-not $EnableWatch) {
    Write-Output 'Background monitoring is disabled. To enable it, rerun: .\install.ps1 -EnableWatch'
    exit 0
}

$Action = New-ScheduledTaskAction -Execute $Program -Argument $WatchArguments
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description 'Audits and repairs Codex derived thread indexes for the current user.' `
    -Force | Out-Null

Start-Process -FilePath $Program -ArgumentList $WatchArguments -WindowStyle Hidden
Write-Output "Scheduled task: $TaskName"
Write-Output "Interval: $IntervalSeconds seconds"
Write-Output "Log: $(Join-Path $DataRoot 'logs\watch.log')"
