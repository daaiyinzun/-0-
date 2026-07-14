$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Scripts = @(
    (Join-Path $Root 'install.ps1'),
    (Join-Path $Root 'uninstall.ps1')
)

foreach ($Script in $Scripts) {
    $Tokens = $null
    $Errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile(
        $Script,
        [ref]$Tokens,
        [ref]$Errors
    )
    if ($Errors.Count -gt 0) {
        throw "PowerShell syntax error in $Script`: $($Errors | Out-String)"
    }
}

$StrictUtf8 = New-Object System.Text.UTF8Encoding($false, $true)
$GuidePath = Get-ChildItem -LiteralPath (Join-Path $Root 'docs\zh-CN') -Filter '*.md' -File |
    Select-Object -ExpandProperty FullName -First 1
if (-not $GuidePath) {
    throw 'The zh-CN guide was not found.'
}
foreach ($Path in @((Join-Path $Root 'README.md'), $GuidePath)) {
    [void]$StrictUtf8.GetString([System.IO.File]::ReadAllBytes($Path))
}

$Guide = Get-Content -LiteralPath $GuidePath -Raw -Encoding UTF8
$Advanced = Get-Content -LiteralPath (Join-Path $Root 'docs\advanced.md') -Raw -Encoding UTF8
$RequiredCommands = @(
    '.\codex-thread-doctor-cli.exe audit',
    '.\codex-thread-doctor-cli.exe repair-index --apply',
    '.\codex-thread-doctor-cli.exe diagnose-uac',
    '.\codex-thread-doctor-cli.exe fix-uac --apply',
    '.\codex-thread-doctor-cli.exe restore --backup ',
    '.\install.ps1 -EnableWatch',
    '.\uninstall.ps1',
    '.\uninstall.ps1 -PurgeData'
)
foreach ($Command in $RequiredCommands) {
    if (-not $Advanced.Contains($Command)) {
        throw "Advanced guide is missing documented command: $Command"
    }
}

if ($Guide.Contains('codex-thread-doctor-cli.exe')) {
    throw 'The beginner guide must not expose CLI commands.'
}
if (($Guide -split "`n").Count -gt 60) {
    throw 'The beginner guide has become too long.'
}
$Ci = Get-Content -LiteralPath (Join-Path $Root '.github\workflows\ci.yml') -Raw -Encoding UTF8
$Release = Get-Content -LiteralPath (Join-Path $Root '.github\workflows\release.yml') -Raw -Encoding UTF8
if (-not $Ci.Contains('pull_request:') -or -not $Ci.Contains('contents: read')) {
    throw 'CI must run for pull requests with read-only repository permissions.'
}
if (-not $Release.Contains('persist-credentials: false') -or -not $Release.Contains('SHA256SUMS.txt')) {
    throw 'Release workflow is missing credential or checksum safeguards.'
}

Write-Output 'PowerShell syntax, UTF-8, and guide command validation passed.'
