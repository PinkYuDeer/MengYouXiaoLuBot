[CmdletBinding()]
param(
    [string[]]$Room,
    [string]$Start,
    [string]$End,
    [string]$Output = 'outputs\online\微信群成员变动.xlsx'
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
Push-Location $projectRoot
try {
    $arguments = @('run', 'wechat-member-changes', '--output', $Output)
    foreach ($roomValue in $Room) { $arguments += @('--room', $roomValue) }
    if ($Start) { $arguments += @('--start', $Start) }
    if ($End) { $arguments += @('--end', $End) }
    & uv @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Member-change workbook export failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
