$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$docker = Get-Command docker -CommandType Application -ErrorAction Stop | Select-Object -First 1
Push-Location $projectRoot
try {
    & $docker.Source compose stop
    if ($LASTEXITCODE -ne 0) {
        throw "Docker stop failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
Write-Host 'Collector stopped. Local login and message data were kept.'
