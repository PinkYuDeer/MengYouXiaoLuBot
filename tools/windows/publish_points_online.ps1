[CmdletBinding()]
param(
    [string]$Date,
    [string[]]$Room,
    [switch]$Trust,
    [switch]$LocalOnly,
    [switch]$AllowLocalUpload,
    [switch]$Force,
    [string]$Url,
    [string]$Output
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path

if (-not $LocalOnly -and -not $AllowLocalUpload) {
    throw 'This Windows checkout is test/synchronization-only. Use -LocalOnly here, or explicitly pass -AllowLocalUpload for an intentional one-off synchronization test. Production uploads run on /opt/wechat-points.'
}

function Resolve-ProjectPath([string]$Candidate) {
    if ([IO.Path]::IsPathRooted($Candidate)) {
        return [IO.Path]::GetFullPath($Candidate)
    }
    return [IO.Path]::GetFullPath((Join-Path $projectRoot $Candidate))
}

function Get-OnlinePublishConfiguration {
    foreach ($candidate in @(Get-ChildItem -LiteralPath (Join-Path $projectRoot 'config') -Filter '*.json' -File)) {
        try {
            $payload = Get-Content -LiteralPath $candidate.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($payload.url -and $payload.output) {
                return $payload
            }
        }
        catch {
            continue
        }
    }
    throw 'The online points configuration JSON was not found under config.'
}

function Get-ConfiguredOutputPaths([object]$Configuration) {
    $paths = New-Object System.Collections.Generic.List[string]
    if ($Output) {
        $paths.Add((Resolve-ProjectPath $Output))
    }
    else {
        $paths.Add((Resolve-ProjectPath ([string]$Configuration.output)))
    }
    if ($Configuration.captain_output) {
        $paths.Add((Resolve-ProjectPath ([string]$Configuration.captain_output)))
    }
    return @($paths)
}

function Get-ArchiveCandidates(
    [string]$OnlineDirectory,
    [string]$OldPointsDirectory,
    [string]$StateDirectory,
    [string[]]$MainOutputs,
    [string]$PeriodDate
) {
    $paths = New-Object System.Collections.Generic.List[string]
    $seen = @{}

    foreach ($mainOutput in $MainOutputs) {
        $mainState = [IO.Path]::ChangeExtension($mainOutput, '.state.json')
        foreach ($path in @($mainOutput, $mainState)) {
            if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) {
                $resolved = [IO.Path]::GetFullPath($path)
                if (-not $seen.ContainsKey($resolved)) {
                    $seen[$resolved] = $true
                    $paths.Add($resolved)
                }
            }
        }
    }

    if (Test-Path -LiteralPath $OnlineDirectory -PathType Container) {
        foreach ($file in @(Get-ChildItem -LiteralPath $OnlineDirectory -File -Filter "points-*-$PeriodDate.xlsx")) {
            $resolved = [IO.Path]::GetFullPath($file.FullName)
            if (-not $seen.ContainsKey($resolved)) {
                $seen[$resolved] = $true
                $paths.Add($resolved)
            }
        }
    }
    if (Test-Path -LiteralPath $OldPointsDirectory -PathType Container) {
        foreach ($file in @(Get-ChildItem -LiteralPath $OldPointsDirectory -File -Filter "points-*-$PeriodDate.xlsx")) {
            $resolved = [IO.Path]::GetFullPath($file.FullName)
            if (-not $seen.ContainsKey($resolved)) {
                $seen[$resolved] = $true
                $paths.Add($resolved)
            }
        }
    }
    if (Test-Path -LiteralPath $StateDirectory -PathType Container) {
        foreach ($file in @(Get-ChildItem -LiteralPath $StateDirectory -File)) {
            $resolved = [IO.Path]::GetFullPath($file.FullName)
            if (-not $seen.ContainsKey($resolved)) {
                $seen[$resolved] = $true
                $paths.Add($resolved)
            }
        }
    }
    return @($paths)
}

function Add-FilesToDateArchive(
    [string[]]$Paths,
    [string]$ArchivePath,
    [string]$OnlineDirectory,
    [string]$OldPointsDirectory,
    [string]$StateDirectory
) {
    if (@($Paths).Count -eq 0) {
        return
    }

    $archiveDirectory = Split-Path -Parent $ArchivePath
    if (-not (Test-Path -LiteralPath $archiveDirectory -PathType Container)) {
        New-Item -ItemType Directory -Path $archiveDirectory | Out-Null
    }

    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::Open(
        $ArchivePath,
        [System.IO.Compression.ZipArchiveMode]::Update
    )
    $archived = New-Object System.Collections.Generic.List[string]
    try {
        $batchName = [DateTime]::Now.ToString('yyyyMMdd-HHmmssfff')
        foreach ($path in $Paths) {
            $source = [IO.Path]::GetFullPath($path)
            $category = 'external'
            if ($source.StartsWith($StateDirectory + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
                $category = 'legacy-state'
            }
            elseif ($source.StartsWith($OnlineDirectory + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
                $category = 'online'
            }
            elseif ($source.StartsWith($OldPointsDirectory + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
                $category = 'legacy-points'
            }

            $entryName = "$batchName/$category/$([IO.Path]::GetFileName($source))"
            $suffix = 2
            while ($archive.GetEntry($entryName)) {
                $entryName = "$batchName/$category/$([IO.Path]::GetFileNameWithoutExtension($source))-$suffix$([IO.Path]::GetExtension($source))"
                $suffix++
            }
            $entry = $archive.CreateEntry($entryName, [System.IO.Compression.CompressionLevel]::Optimal)
            $entryStream = $entry.Open()
            $sourceStream = [IO.File]::OpenRead($source)
            try {
                $sourceStream.CopyTo($entryStream)
            }
            finally {
                $sourceStream.Dispose()
                $entryStream.Dispose()
            }
            $archived.Add($source)
        }
    }
    finally {
        $archive.Dispose()
    }

    # Migrate only files from the two obsolete directories. Never recursively
    # remove either directory, and never remove a current online output here.
    foreach ($source in $archived) {
        $oldPointsPrefix = $OldPointsDirectory + [IO.Path]::DirectorySeparatorChar
        $statePrefix = $StateDirectory + [IO.Path]::DirectorySeparatorChar
        if (
            $source.StartsWith($oldPointsPrefix, [StringComparison]::OrdinalIgnoreCase) -or
            $source.StartsWith($statePrefix, [StringComparison]::OrdinalIgnoreCase)
        ) {
            Remove-Item -LiteralPath $source -Force
        }
    }
    if (
        (Test-Path -LiteralPath $StateDirectory -PathType Container) -and
        @(Get-ChildItem -LiteralPath $StateDirectory -Force).Count -eq 0
    ) {
        Remove-Item -LiteralPath $StateDirectory -Force
    }

    Write-Host "Archived $($archived.Count) existing file(s): $ArchivePath"
}

function Invoke-DetailedExport(
    [string]$ExportScript,
    [string]$PeriodDate,
    [string]$RoomValue
) {
    function ConvertTo-PowerShellLiteral([string]$Value) {
        return "'" + $Value.Replace("'", "''") + "'"
    }

    $commandParts = @(
        '&',
        (ConvertTo-PowerShellLiteral $ExportScript),
        '-Date',
        (ConvertTo-PowerShellLiteral $PeriodDate),
        '-OutputDirectory',
        (ConvertTo-PowerShellLiteral 'outputs\online')
    )
    if ($RoomValue) {
        $commandParts += @('-Room', (ConvertTo-PowerShellLiteral $RoomValue))
    }
    if ($Trust) {
        $commandParts += '-Trust'
    }
    $encodedCommand = [Convert]::ToBase64String(
        [Text.Encoding]::Unicode.GetBytes(($commandParts -join ' '))
    )
    $exportStartedAt = [DateTime]::UtcNow.AddSeconds(-2)
    Write-Host "  Starting detailed workbook process$(if ($RoomValue) { " for room $RoomValue" } else { '' })..."
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand $encodedCommand
    if ($LASTEXITCODE -ne 0) {
        $description = if ($RoomValue) { " for room $RoomValue" } else { '' }
        throw "Detailed points export$description failed with exit code $LASTEXITCODE."
    }

    $freshOutputs = @(
        Get-ChildItem -LiteralPath (Resolve-ProjectPath 'outputs\online') `
            -File -Filter "points-*-$PeriodDate.xlsx" |
            Where-Object { $_.LastWriteTimeUtc -ge $exportStartedAt }
    )
    if ($RoomValue) {
        $freshRoomOutputs = @($freshOutputs | Where-Object { $_.Name -notlike 'points-all-rooms-*' })
        if ($freshRoomOutputs.Count -eq 0) {
            throw "Detailed points export for room $RoomValue reported success but produced no workbook."
        }
    }
    else {
        $combinedName = "points-all-rooms-$PeriodDate.xlsx"
        $hasCombined = @($freshOutputs | Where-Object { $_.Name -eq $combinedName }).Count -eq 1
        $roomOutputCount = @($freshOutputs | Where-Object { $_.Name -notlike 'points-all-rooms-*' }).Count
        if (-not $hasCombined -or $roomOutputCount -eq 0) {
            throw 'Detailed points export reported success but did not produce room and combined workbooks.'
        }
    }
}

$detailDate = $Date
if (-not $detailDate) {
    try {
        $chinaTimeZone = [TimeZoneInfo]::FindSystemTimeZoneById('China Standard Time')
    }
    catch {
        $chinaTimeZone = [TimeZoneInfo]::FindSystemTimeZoneById('Asia/Shanghai')
    }
    $chinaToday = [TimeZoneInfo]::ConvertTime(
        [DateTimeOffset]::UtcNow,
        $chinaTimeZone
    ).Date
    $detailDate = $chinaToday.AddDays(-1).ToString('yyyy-MM-dd')
}
$requestedRooms = @($Room | Where-Object { $_ })

$onlineDirectory = Resolve-ProjectPath 'outputs\online'
$oldPointsDirectory = Resolve-ProjectPath 'outputs\points'
$stateDirectory = Join-Path $onlineDirectory '.state'
$historyDirectory = Join-Path $onlineDirectory 'history'
$archivePath = Join-Path $historyDirectory "$detailDate.zip"
$publishConfiguration = Get-OnlinePublishConfiguration
$mainOutputs = @(Get-ConfiguredOutputPaths -Configuration $publishConfiguration)
$memberChangesOutput = Resolve-ProjectPath 'outputs\online\微信群成员变动.xlsx'
$mainOutputs += $memberChangesOutput

if (-not (Test-Path -LiteralPath $onlineDirectory -PathType Container)) {
    New-Item -ItemType Directory -Path $onlineDirectory | Out-Null
}

$archiveCandidates = Get-ArchiveCandidates `
    -OnlineDirectory $onlineDirectory `
    -OldPointsDirectory $oldPointsDirectory `
    -StateDirectory $stateDirectory `
    -MainOutputs $mainOutputs `
    -PeriodDate $detailDate
Add-FilesToDateArchive `
    -Paths $archiveCandidates `
    -ArchivePath $archivePath `
    -OnlineDirectory $onlineDirectory `
    -OldPointsDirectory $oldPointsDirectory `
    -StateDirectory $stateDirectory

Push-Location $projectRoot
try {
    if (-not $LocalOnly) {
        $installedKdocs = Join-Path $env:LOCALAPPDATA 'kdocs-cli\kdocs-cli.exe'
        if (-not (Test-Path -LiteralPath $installedKdocs -PathType Leaf)) {
            throw 'kdocs-cli is missing. Run .\lib\kdocs\scripts\setup.ps1, then run kdocs-cli auth login.'
        }
        # Microsoft Store Python cannot execute files below LocalAppData. Keep
        # a credential-free local copy of the CLI beside the project; it still
        # reads the login token from the operating-system keychain.
        $runtimeDirectory = Join-Path $projectRoot '.runtime'
        $runtimeKdocs = Join-Path $runtimeDirectory 'kdocs-cli.exe'
        if (-not (Test-Path -LiteralPath $runtimeDirectory -PathType Container)) {
            New-Item -ItemType Directory -Path $runtimeDirectory | Out-Null
        }
        if (
            -not (Test-Path -LiteralPath $runtimeKdocs -PathType Leaf) -or
            (Get-Item -LiteralPath $installedKdocs).LastWriteTimeUtc -gt
                (Get-Item -LiteralPath $runtimeKdocs -ErrorAction SilentlyContinue).LastWriteTimeUtc
        ) {
            Copy-Item -LiteralPath $installedKdocs -Destination $runtimeKdocs -Force
        }
        $env:KDOCS_CLI = $runtimeKdocs
    }

    $arguments = @('run', 'wechat-points-publish', '--with-captain-summary')
    if ($Date) { $arguments += @('--date', $Date) }
    foreach ($roomValue in $requestedRooms) { $arguments += @('--room', $roomValue) }
    if ($Trust) { $arguments += '--trust' }
    if ($LocalOnly) { $arguments += '--local-only' }
    if ($Force) { $arguments += '--force' }
    if ($Url) { $arguments += @('--url', $Url) }
    if ($Output) { $arguments += @('--output', $Output) }

    & uv @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Online points publishing failed with exit code $LASTEXITCODE."
    }

    $exportScript = Join-Path $PSScriptRoot 'export_points_excel.ps1'
    Write-Host "Detailed per-room points export for $detailDate"
    if ($requestedRooms.Count -gt 0) {
        foreach ($roomValue in $requestedRooms) {
            Invoke-DetailedExport `
                -ExportScript $exportScript `
                -PeriodDate $detailDate `
                -RoomValue $roomValue
        }
    }
    else {
        Invoke-DetailedExport `
            -ExportScript $exportScript `
            -PeriodDate $detailDate `
            -RoomValue ''
    }

    Write-Host 'Member-change workbook'
    $memberArguments = @('run', 'wechat-member-changes', '--output', $memberChangesOutput)
    foreach ($roomValue in $requestedRooms) { $memberArguments += @('--room', $roomValue) }
    & uv @memberArguments
    if ($LASTEXITCODE -ne 0) {
        throw "Member-change workbook export failed with exit code $LASTEXITCODE."
    }

    # Run this last so its management-check summary is the final log block.
    $captainArguments = @('run', 'wechat-captains-publish', '--date', $detailDate, '--no-startup-summary')
    foreach ($roomValue in $requestedRooms) { $captainArguments += @('--room', $roomValue) }
    if ($Trust) { $captainArguments += '--trust' }
    if ($LocalOnly) { $captainArguments += '--local-only' }
    if ($Force) { $captainArguments += '--force' }
    & uv @captainArguments
    if ($LASTEXITCODE -ne 0) {
        throw "Captain car-count publishing failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
