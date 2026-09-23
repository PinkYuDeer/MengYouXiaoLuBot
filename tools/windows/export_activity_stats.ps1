[CmdletBinding()]
param(
    [string]$Date,
    [string[]]$Room,
    [switch]$Trust,
    [string]$Output
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
Push-Location $projectRoot
try {
    $arguments = @('run', 'wechat-activity-export')
    if ($Date) { $arguments += @('--date', $Date) }
    foreach ($roomValue in $Room) { $arguments += @('--room', $roomValue) }
    if ($Trust) { $arguments += '--trust' }
    if ($Output) { $arguments += @('--output', $Output) }
    & uv @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Activity workbook export failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
