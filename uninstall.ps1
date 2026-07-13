[CmdletBinding()]
param(
    [switch]$PurgeData
)

$ErrorActionPreference = 'Stop'
$TaskName = 'Codex Thread Doctor Watch'
$DataRoot = Join-Path $env:LOCALAPPDATA 'CodexThreadDoctor'
$ExpectedRoot = [System.IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'CodexThreadDoctor'))
$ResolvedRoot = [System.IO.Path]::GetFullPath($DataRoot)

if ($ResolvedRoot -ne $ExpectedRoot -or (Split-Path -Leaf $ResolvedRoot) -ne 'CodexThreadDoctor') {
    throw 'Safety check failed: refusing to remove an unexpected directory.'
}

$Task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($Task) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {
        $_.Name -eq 'codex-thread-doctor.exe' -or
        ($_.CommandLine -and $_.CommandLine -like '*CodexThreadDoctor*codex_thread_doctor.py*watch*')
    } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

if ($PurgeData) {
    if (Test-Path -LiteralPath $ResolvedRoot) {
        Remove-Item -LiteralPath $ResolvedRoot -Recurse -Force
    }
    Write-Output 'Uninstalled and removed the program, logs, and backups.'
}
else {
    foreach ($child in @('bin', 'logs', 'locks')) {
        $path = Join-Path $ResolvedRoot $child
        if (Test-Path -LiteralPath $path) {
            Remove-Item -LiteralPath $path -Recurse -Force
        }
    }
    Write-Output "Background monitoring was removed. Backups remain in: $(Join-Path $ResolvedRoot 'backups')"
}
