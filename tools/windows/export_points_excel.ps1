param(
    # Omit -Room to export every room in the room-alias CSV plus a combined workbook.
    [string]$Room = '',
    [string]$Date = '',
    [string]$Start = '',
    [string]$End = '',
    [string]$Output = '',
    [string]$OutputDirectory = 'outputs\points',
    [switch]$Trust,
    [double]$WatchSeconds = 0
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding
$env:PYTHONUTF8 = '1'

if (($Start -and -not $End) -or ($End -and -not $Start)) {
    throw '-Start and -End must be provided together.'
}
if ($Date -and ($Start -or $End)) {
    throw '-Date cannot be combined with -Start/-End.'
}
if (-not $Room -and $Output) {
    throw '-Output can only be used together with -Room. Multi-room export uses stable default filenames.'
}

$uvCommand = Get-Command uv -CommandType Application -ErrorAction Stop | Select-Object -First 1
if (-not $uvCommand) {
    throw 'uv executable was not found on PATH. Run tools\windows\01-setup.cmd first.'
}

$periodLabel = if ($Date) { $Date } elseif ($Start) { 'custom-range' } else { 'all-history' }

function Resolve-OutputPath([string]$Candidate) {
    $rooted = if ([IO.Path]::IsPathRooted($Candidate)) {
        $Candidate
    }
    else {
        Join-Path $projectRoot $Candidate
    }
    return [IO.Path]::GetFullPath($rooted)
}

function Get-SafeFileLabel([string]$Candidate) {
    $label = $Candidate -replace '[^A-Za-z0-9_.-]', '_'
    if (-not $label) { return 'room' }
    return $label
}

$roomTargets = @()
if ($Room) {
    $roomTargets = @([pscustomobject]@{ Query = $Room; ShortName = '' })
}
else {
    # Keep this script ASCII-only so Windows PowerShell 5.1 can parse it
    # without relying on a UTF-8 BOM. Identify the room CSV by its third
    # column values instead of embedding Chinese headers or a Chinese path.
    $roomTablePath = $null
    $roomTableRows = @()
    foreach ($candidate in @(Get-ChildItem -LiteralPath (Join-Path $projectRoot 'config') -Filter '*.csv' -File)) {
        $candidateRows = @(Import-Csv -LiteralPath $candidate.FullName -Encoding UTF8)
        if ($candidateRows.Count -eq 0) {
            continue
        }
        $properties = @($candidateRows[0].PSObject.Properties)
        if ($properties.Count -ge 3 -and ([string]$properties[2].Value) -match '@chatroom$') {
            $roomTablePath = $candidate.FullName
            $roomTableRows = $candidateRows
            break
        }
    }
    if (-not $roomTablePath) {
        throw 'The room-alias CSV was not found under config.'
    }
    $seenRooms = @{}
    foreach ($row in $roomTableRows) {
        $properties = @($row.PSObject.Properties)
        $shortName = [string]$properties[1].Value
        $roomId = [string]$properties[2].Value
        if (-not $shortName -or -not $roomId -or $seenRooms.ContainsKey($roomId)) {
            continue
        }
        $seenRooms[$roomId] = $true
        $roomTargets += [pscustomobject]@{ Query = $shortName; ShortName = $shortName }
    }
    if ($roomTargets.Count -eq 0) {
        throw "No valid rooms were found in $roomTablePath"
    }
}

$temporaryBase = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$temporaryRoot = Join-Path $temporaryBase ("wechat-points-excel-" + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $temporaryRoot

Write-Host 'Wechat points export'
Write-Host "  Rooms: $((@($roomTargets | ForEach-Object { $_.Query })) -join ', ')"
Write-Host "  Mode:  $(if ($Trust) { 'Trust' } else { 'Strict' })"
if ($Room -and $Output) {
    Write-Host "  Output: $(Resolve-OutputPath $Output)"
}
elseif ($Room) {
    Write-Host "  Output: $OutputDirectory\points-<room>-$periodLabel.xlsx"
}
else {
    Write-Host "  Output: one workbook per room + $OutputDirectory\points-all-rooms-$periodLabel.xlsx"
}

function Invoke-PointsAnalysis(
    [string]$RoomQuery,
    [string]$AnalysisPath,
    [int]$Index,
    [int]$Count
) {
    Write-Host "[1/3][$Index/$Count] Analyzing room $RoomQuery..."
    $arguments = @(
        'run', 'wechat-stats', 'points', $RoomQuery,
        '--json-output', $AnalysisPath,
        '--progress'
    )
    if ($Date) {
        $arguments += @('--date', $Date)
    }
    elseif ($Start) {
        $arguments += @('--start', $Start, '--end', $End)
    }
    if ($Trust) {
        $arguments += '--trust'
    }

    Push-Location $projectRoot
    $previousPreference = $ErrorActionPreference
    $exitCode = -1
    try {
        # Keep the in-place progress bar on stderr and discard the large JSON stdout payload.
        $ErrorActionPreference = 'Continue'
        & $uvCommand.Source @arguments | Out-Null
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
        Pop-Location
    }
    if ($exitCode -ne 0) {
        throw "Points analysis failed for room $RoomQuery with exit code $exitCode."
    }
}

function Invoke-WorkbookBuilder(
    [string[]]$Arguments,
    [string]$Description
) {
    $commandArguments = @('run', 'wechat-points-workbook') + $Arguments
    Push-Location $projectRoot
    $previousPreference = $ErrorActionPreference
    $exitCode = -1
    try {
        $ErrorActionPreference = 'Continue'
        & $uvCommand.Source @commandArguments | Out-Null
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
        Pop-Location
    }
    if ($exitCode -ne 0) {
        if ($WatchSeconds -gt 0) {
            Write-Warning "$Description failed with exit code $exitCode; watch mode will retry."
            return $false
        }
        throw "$Description failed with exit code $exitCode."
    }
    return $true
}

try {
    do {
        $analysisPaths = @()
        $roomOutputs = @()
        $allBuildsSucceeded = $true

        for ($index = 0; $index -lt $roomTargets.Count; $index++) {
            $target = $roomTargets[$index]
            $analysisPath = Join-Path $temporaryRoot ("analysis-{0}.json" -f ($index + 1))
            Invoke-PointsAnalysis $target.Query $analysisPath ($index + 1) $roomTargets.Count
            $analysisPaths += $analysisPath

            $analysis = Get-Content -LiteralPath $analysisPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $roomLabel = if ($analysis.room_short_name) {
                Get-SafeFileLabel ([string]$analysis.room_short_name)
            }
            else {
                Get-SafeFileLabel ([string]$analysis.room_username)
            }
            $roomOutput = if ($Room -and $Output) {
                Resolve-OutputPath $Output
            }
            else {
                Resolve-OutputPath (Join-Path $OutputDirectory ("points-{0}-{1}.xlsx" -f $roomLabel, $periodLabel))
            }
            $roomOutputs += $roomOutput
            Write-Host "[2/3][$($index + 1)/$($roomTargets.Count)] Building room workbook: $roomOutput"
            $built = Invoke-WorkbookBuilder `
                -Arguments @('room', $analysisPath, $roomOutput) `
                -Description "Workbook export for room $($target.Query)"
            if (-not $built) {
                $allBuildsSucceeded = $false
            }
        }

        $combinedOutput = ''
        if (-not $Room) {
            $combinedOutput = Resolve-OutputPath (Join-Path $OutputDirectory ("points-all-rooms-{0}.xlsx" -f $periodLabel))
            Write-Host "[2/3][summary] Building combined rank/points workbook: $combinedOutput"
            $combinedArguments = @('combined', $combinedOutput) + $analysisPaths
            $built = Invoke-WorkbookBuilder `
                -Arguments $combinedArguments `
                -Description 'Combined workbook export'
            if (-not $built) {
                $allBuildsSucceeded = $false
            }
        }

        if ($allBuildsSucceeded) {
            Write-Host '[3/3] Workbook export complete.'
            foreach ($path in $roomOutputs) {
                Write-Host "  Updated: $path"
            }
            if ($combinedOutput) {
                Write-Host "  Updated: $combinedOutput"
            }
        }

        if ($WatchSeconds -gt 0) {
            Start-Sleep -Seconds ([Math]::Max(5, $WatchSeconds))
        }
    } while ($WatchSeconds -gt 0)
}
finally {
    $resolvedTemporaryRoot = [IO.Path]::GetFullPath($temporaryRoot)
    $separators = [char[]]@(
        [IO.Path]::DirectorySeparatorChar,
        [IO.Path]::AltDirectorySeparatorChar
    )
    $temporaryPrefix = $temporaryBase.TrimEnd($separators) + [IO.Path]::DirectorySeparatorChar
    $safeTemporaryRoot = (
        $resolvedTemporaryRoot.StartsWith($temporaryPrefix, [StringComparison]::OrdinalIgnoreCase) -and
        (Split-Path -Leaf $resolvedTemporaryRoot).StartsWith('wechat-points-excel-')
    )
    if (-not $safeTemporaryRoot) {
        Write-Warning "Refusing to clean unexpected temporary path: $resolvedTemporaryRoot"
    }
    elseif (Test-Path -LiteralPath $resolvedTemporaryRoot) {
        try {
            # This directory contains only generated JSON. It never contains links or junctions.
            Remove-Item -LiteralPath $resolvedTemporaryRoot -Recurse -Force
        }
        catch {
            Write-Warning "Could not remove temporary export directory: $($_.Exception.Message)"
        }
    }
}
