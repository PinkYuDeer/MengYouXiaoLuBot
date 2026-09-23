$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

if (-not (Test-Path -LiteralPath (Join-Path $projectRoot '.env'))) {
    throw 'Local setup is incomplete. Run tools\windows\01-setup.cmd first.'
}
$docker = Get-Command docker -CommandType Application -ErrorAction Stop | Select-Object -First 1
Push-Location $projectRoot
try {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $docker.Source compose up -d
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    if ($exitCode -ne 0) {
        throw "Docker startup failed with exit code $exitCode. Make sure Docker Desktop is running."
    }
    & $docker.Source compose ps
}
finally {
    Pop-Location
}

Start-Process 'https://localhost:3101'
Write-Host ''
Write-Host 'The login page was opened. Complete the certificate warning and scan the QR code.'
Write-Host 'After login, the browser page may be closed; Docker Desktop must keep running.'
