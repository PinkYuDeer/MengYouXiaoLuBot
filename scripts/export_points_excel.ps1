param(
    [string]$Room = '48872334474@chatroom',
    [string]$Date = '',
    [string]$Start = '',
    [string]$End = '',
    [string]$Output = '',
    [switch]$Trust,
    [double]$WatchSeconds = 0,
    [string]$NodePath = 'C:\Users\pinky\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\bin\node.exe',
    [string]$NodeModulesPath = 'C:\Users\pinky\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\node_modules'
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if (($Start -and -not $End) -or ($End -and -not $Start)) {
    throw '-Start and -End must be provided together.'
}
if ($Date -and ($Start -or $End)) {
    throw '-Date cannot be combined with -Start/-End.'
}
if (-not $Output) {
    $label = if ($Date) { $Date } elseif ($Start) { 'custom-range' } else { 'all-history' }
    $Output = Join-Path $projectRoot "outputs\points\points-$label.xlsx"
}
$outputCandidate = if ([IO.Path]::IsPathRooted($Output)) {
    $Output
} else {
    Join-Path $projectRoot $Output
}
$outputPath = [IO.Path]::GetFullPath($outputCandidate)
$temporaryBase = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$temporaryRoot = Join-Path $temporaryBase ("wechat-points-excel-" + [guid]::NewGuid().ToString('N'))
Write-Host "Wechat points export"
Write-Host "  Room:  $Room"
Write-Host "  Mode:  $(if ($Trust) { 'Trust' } else { 'Strict' })"
Write-Host "  Output: $outputPath"
Write-Progress -Activity 'Wechat points export' -Status 'Preparing runtime' -PercentComplete 2
$null = New-Item -ItemType Directory -Path $temporaryRoot

try {
    $junction = Join-Path $temporaryRoot 'node_modules'
    $null = New-Item -ItemType Junction -Path $junction -Target $NodeModulesPath
    $temporaryBuilder = Join-Path $temporaryRoot 'build_points_workbook.mjs'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'build_points_workbook.mjs') -Destination $temporaryBuilder
    $analysisPath = Join-Path $temporaryRoot 'analysis.json'
    $previewPath = Join-Path $temporaryRoot 'previews'

    do {
        Write-Host '[1/3] Reading messages and matching players...'
        Write-Progress -Activity 'Wechat points export' -Status 'Analyzing messages' -PercentComplete 10
        $arguments = @('run', 'wechat-stats', 'points', $Room, '--json-output', $analysisPath, '--progress')
        if ($Date) {
            $arguments += @('--date', $Date)
        } elseif ($Start) {
            $arguments += @('--start', $Start, '--end', $End)
        }
        if ($Trust) {
            $arguments += '--trust'
        }
        & uv @arguments | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Points analysis failed with exit code $LASTEXITCODE."
        }

        Write-Host '[2/3] Building and verifying workbook...'
        Write-Progress -Activity 'Wechat points export' -Status 'Building workbook' -PercentComplete 65
        $null = New-Item -ItemType Directory -Path ([IO.Path]::GetDirectoryName($outputPath)) -Force
        & $NodePath $temporaryBuilder $analysisPath $outputPath $previewPath
        if ($LASTEXITCODE -ne 0) {
            throw "Excel export failed with exit code $LASTEXITCODE."
        }
        Write-Progress -Activity 'Wechat points export' -Status 'Workbook saved' -PercentComplete 100
        Write-Host '[3/3] Workbook saved.'
        Write-Host "Updated: $outputPath"

        if ($WatchSeconds -gt 0) {
            Start-Sleep -Seconds ([Math]::Max(5, $WatchSeconds))
        }
    } while ($WatchSeconds -gt 0)
}
finally {
    Write-Progress -Activity 'Wechat points export' -Completed
    $resolvedTemporaryRoot = [IO.Path]::GetFullPath($temporaryRoot)
    if ($resolvedTemporaryRoot.StartsWith($temporaryBase, [StringComparison]::OrdinalIgnoreCase) -and
        (Split-Path -Leaf $resolvedTemporaryRoot).StartsWith('wechat-points-excel-')) {
        Remove-Item -LiteralPath $resolvedTemporaryRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
