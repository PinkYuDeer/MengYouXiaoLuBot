$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding

function Refresh-ProcessPath {
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machinePath;$userPath"
}

function New-RandomSecret {
    $bytes = New-Object byte[] 36
    $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $generator.GetBytes($bytes)
    }
    finally {
        $generator.Dispose()
    }
    return [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', 'A').Replace('/', 'B')
}

function Invoke-NativeChecked([string]$Description, [scriptblock]$Command) {
    $previousPreference = $ErrorActionPreference
    $exitCode = -1
    try {
        $ErrorActionPreference = 'Continue'
        & $Command
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    if ($exitCode -ne 0) {
        throw "$Description failed with exit code $exitCode."
    }
}

Write-Host 'WeChat points - first-time setup'
Write-Host '  1/5 Checking Docker Desktop...'
$docker = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $docker) {
    throw 'Docker Desktop is not installed. Install it from https://docs.docker.com/desktop/setup/install/windows-install/ and run this file again.'
}
$previousPreference = $ErrorActionPreference
try {
    $ErrorActionPreference = 'Continue'
    & $docker.Source info *> $null
    $dockerExitCode = $LASTEXITCODE
}
finally {
    $ErrorActionPreference = $previousPreference
}
if ($dockerExitCode -ne 0) {
    throw 'Docker Desktop is installed but not running. Start Docker Desktop, wait until it is ready, and run this file again.'
}

Write-Host '  2/5 Checking uv and Python...'
$uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $uv) {
    $winget = Get-Command winget -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $winget) {
        throw 'uv is missing and WinGet is unavailable. Install uv from https://docs.astral.sh/uv/getting-started/installation/ and run this file again.'
    }
    Write-Host '      Installing uv with WinGet...'
    Invoke-NativeChecked 'uv installation' {
        & $winget.Source install --id=astral-sh.uv -e --accept-package-agreements --accept-source-agreements
    }
    Refresh-ProcessPath
    $uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $uv) {
        throw 'uv was installed but is not visible yet. Close this window, then run tools\windows\01-setup.cmd again.'
    }
}

Write-Host '  3/5 Creating local secrets and installing dependencies...'
$envExample = Join-Path $projectRoot '.env.example'
$envPath = Join-Path $projectRoot '.env'
if (-not (Test-Path -LiteralPath $envPath)) {
    $content = [IO.File]::ReadAllText($envExample)
    $content = $content.Replace('replace-with-a-strong-password', (New-RandomSecret))
    $content = $content.Replace('replace-with-a-long-random-token', (New-RandomSecret))
    [IO.File]::WriteAllText($envPath, $content, [Text.UTF8Encoding]::new($false))
    Write-Host '      A new .env file was created locally. Secrets were not displayed.'
}
else {
    Write-Host '      Existing .env kept unchanged.'
}
Push-Location $projectRoot
try {
    Invoke-NativeChecked 'Python dependency installation' {
        & $uv.Source sync --locked
    }
    Write-Host '  4/5 Installing the Kdocs publishing client...'
    Invoke-NativeChecked 'Kdocs client installation' {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $projectRoot 'lib\kdocs\scripts\setup.ps1')
    }
    Write-Host '  5/5 Building the collector image (the first build may take several minutes)...'
    Invoke-NativeChecked 'Docker image build' {
        & $docker.Source compose build
    }
}
finally {
    Pop-Location
}

Write-Host ''
Write-Host 'Setup completed. Next, run tools\windows\02-start-login.cmd.'
