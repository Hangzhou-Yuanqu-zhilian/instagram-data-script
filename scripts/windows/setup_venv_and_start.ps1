<#
.SYNOPSIS
Create the project venv, install dependencies, and start the app on Windows.

.DESCRIPTION
This script is the Windows "script B" for teammates who run the project from source.
It will:
1. Create or reuse .venv in the repository root.
2. Install requirements.txt when needed.
3. Reuse the Playwright browser directory prepared by script A.
4. Load .env and run the same startup flow as scripts/start.sh:
   - wait for the database
   - run Alembic migrations
   - start uvicorn

It does not call scripts/start.sh directly because that shell script depends on
Unix shell behavior and the .venv/bin/python path layout, which are not reliable
in pure Windows PowerShell.

The file is intentionally ASCII-only so it can be parsed safely by Windows
PowerShell 5.1 on machines that do not default to UTF-8.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$script:RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$script:ProjectVenvPath = Join-Path $script:RepoRoot ".venv"
$script:ProjectPythonPath = Join-Path $script:ProjectVenvPath "Scripts\python.exe"
$script:RequirementsPath = Join-Path $script:RepoRoot "requirements.txt"
$script:RequirementsMarkerPath = Join-Path $script:ProjectVenvPath ".requirements-installed"
$script:DotEnvPath = Join-Path $script:RepoRoot ".env"
$script:PlaywrightBrowsersPath = Join-Path $script:RepoRoot "data\playwright-browsers"
$script:PortableFfmpegRoot = Join-Path $script:RepoRoot ".windows-bootstrap\ffmpeg"

<#
.SYNOPSIS
Write a step log line with a consistent prefix.

.PARAMETER Message
Message text for the current step.
#>
function Write-Step {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Message
    )

    Write-Host "[start] $Message" -ForegroundColor Green
}

<#
.SYNOPSIS
Refresh the current process PATH from machine and user scope.

.DESCRIPTION
Script A may have installed Python or FFmpeg by winget in the same shell. This
refresh avoids false "command not found" errors before the user opens a new
PowerShell window.
#>
function Sync-ProcessPath {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $segments = @($machinePath, $userPath) | Where-Object { $_ -and $_.Trim() }
    if ($segments.Count -gt 0) {
        $env:Path = ($segments -join ";")
    }
}

<#
.SYNOPSIS
Find the directory that contains portable ffmpeg.exe and ffprobe.exe.

.OUTPUTS
Returns the bin directory path, or $null when no valid portable FFmpeg layout exists.
#>
function Get-PortableFfmpegBinDirectory {
    if (-not (Test-Path $script:PortableFfmpegRoot)) {
        return $null
    }

    $ffmpegExe = Get-ChildItem -Path $script:PortableFfmpegRoot -Filter "ffmpeg.exe" -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $ffmpegExe) {
        return $null
    }

    $binDirectory = Split-Path -Parent $ffmpegExe.FullName
    if (-not (Test-Path (Join-Path $binDirectory "ffprobe.exe"))) {
        return $null
    }

    return $binDirectory
}

<#
.SYNOPSIS
Prepend the repository-local FFmpeg directory to PATH when present.

.OUTPUTS
Returns $true when a usable portable FFmpeg directory was found.
#>
function Add-PortableFfmpegToPath {
    $portableBinDirectory = Get-PortableFfmpegBinDirectory
    if ($null -eq $portableBinDirectory) {
        return $false
    }

    if ($env:Path -notlike "*$portableBinDirectory*") {
        $env:Path = "$portableBinDirectory;$env:Path"
    }

    return $true
}

<#
.SYNOPSIS
Check whether an external command is currently available.

.PARAMETER Name
Command name to look up.

.OUTPUTS
Returns $true when the command exists, otherwise $false.
#>
function Test-ExternalCommand {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name
    )

    return $null -ne (Get-Command $Name -ErrorAction SilentlyContinue)
}

<#
.SYNOPSIS
Validate that a Python launcher provides Python 3.11 or newer.

.PARAMETER FilePath
Python executable or launcher command, such as py or python.

.PARAMETER PrefixArguments
Fixed arguments that must be passed before the version check, such as -3.11.

.OUTPUTS
Returns $true when the launcher works and points to Python 3.11+.
#>
function Test-PythonLauncher {
    param(
        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [string[]]$PrefixArguments = @()
    )

    try {
        & $FilePath @($PrefixArguments + @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)")) | Out-Null
        return $LASTEXITCODE -eq 0
    }
    catch {
        return $false
    }
}

<#
.SYNOPSIS
Find a usable system Python launcher for this repository.

.OUTPUTS
Returns an object with FilePath and PrefixArguments, or $null if none matches.
#>
function Get-PythonLauncher {
    $candidates = @(
        [pscustomobject]@{ FilePath = "py"; PrefixArguments = @("-3.11") }
        [pscustomobject]@{ FilePath = "py"; PrefixArguments = @("-3") }
        [pscustomobject]@{ FilePath = "python"; PrefixArguments = @() }
        [pscustomobject]@{ FilePath = "python3"; PrefixArguments = @() }
    )

    foreach ($candidate in $candidates) {
        if (-not (Test-ExternalCommand -Name $candidate.FilePath)) {
            continue
        }
        if (Test-PythonLauncher -FilePath $candidate.FilePath -PrefixArguments $candidate.PrefixArguments) {
            return $candidate
        }
    }

    return $null
}

<#
.SYNOPSIS
Create or reuse the project virtual environment.

.PARAMETER PythonLauncher
System Python launcher used to create .venv when needed.
#>
function Ensure-ProjectVenv {
    param(
        [Parameter(Mandatory = $true)]
        [pscustomobject]$PythonLauncher
    )

    if (Test-Path $script:ProjectPythonPath) {
        Write-Step "Reusing existing project venv. path=$script:ProjectVenvPath"
        return
    }

    Write-Step "Creating project venv. path=$script:ProjectVenvPath"
    & $PythonLauncher.FilePath @($PythonLauncher.PrefixArguments + @("-m", "venv", $script:ProjectVenvPath))
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create the project virtual environment."
    }
}

<#
.SYNOPSIS
Install or refresh project Python dependencies from requirements.txt.

.DESCRIPTION
A marker file is used to avoid reinstalling dependencies on every run. If
requirements.txt is newer than the marker file, dependencies are installed again.
#>
function Install-ProjectRequirements {
    $needsInstall = $true
    if ((Test-Path $script:RequirementsMarkerPath) -and (Test-Path $script:RequirementsPath)) {
        $markerTime = (Get-Item $script:RequirementsMarkerPath).LastWriteTimeUtc
        $requirementsTime = (Get-Item $script:RequirementsPath).LastWriteTimeUtc
        $needsInstall = $requirementsTime -gt $markerTime
    }

    if (-not $needsInstall) {
        Write-Step "requirements.txt did not change. Skipping pip install."
        return
    }

    Write-Step "Installing Python dependencies from requirements.txt"
    & $script:ProjectPythonPath -m pip install --upgrade pip
    & $script:ProjectPythonPath -m pip install -r $script:RequirementsPath
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to install requirements.txt"
    }

    New-Item -ItemType File -Path $script:RequirementsMarkerPath -Force | Out-Null
}

<#
.SYNOPSIS
Load KEY=VALUE pairs from .env into the current process environment.

.PARAMETER Path
Path to the .env file.

.DESCRIPTION
This parser intentionally supports only the simple .env format used by this
project. Empty lines and lines starting with # are ignored. Single or double
quotes around values are removed.
#>
function Import-DotEnvFile {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    if (-not (Test-Path $Path)) {
        throw ".env file was not found. path=$Path"
    }

    foreach ($line in Get-Content -Path $Path -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) {
            continue
        }

        $separatorIndex = $trimmed.IndexOf("=")
        if ($separatorIndex -lt 1) {
            continue
        }

        $name = $trimmed.Substring(0, $separatorIndex).Trim()
        $value = $trimmed.Substring($separatorIndex + 1).Trim()
        if (
            (($value.StartsWith('"')) -and ($value.EndsWith('"'))) -or
            (($value.StartsWith("'")) -and ($value.EndsWith("'")))
        ) {
            $value = $value.Substring(1, $value.Length - 2)
        }

        [System.Environment]::SetEnvironmentVariable($name, $value, "Process")
    }
}

<#
.SYNOPSIS
Validate required environment variables before startup.

.DESCRIPTION
The required keys mirror scripts/start.sh so missing configuration is reported
early, before database waits or app startup produce a less clear error.
#>
function Assert-RequiredEnvironmentVariables {
    $requiredVariables = @(
        "DATABASE_URL",
        "MINIO_ENDPOINT",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
        "MINIO_BUCKET",
        "APP_HOST",
        "APP_PORT",
        "APP_BASE_URL"
    )

    foreach ($name in $requiredVariables) {
        $value = [System.Environment]::GetEnvironmentVariable($name, "Process")
        if (-not $value -or -not $value.Trim()) {
            throw "Missing required environment variable: $name"
        }
    }
}

<#
.SYNOPSIS
Ensure that Playwright Chromium is available in the repository.

.DESCRIPTION
The preferred path is the browser directory created by script A. If it does not
exist, the script installs Chromium directly with the project venv as a fallback.
#>
function Ensure-PlaywrightBrowsers {
    if (Test-Path $script:PlaywrightBrowsersPath) {
        $env:PLAYWRIGHT_BROWSERS_PATH = $script:PlaywrightBrowsersPath
        Write-Step "Reusing Playwright browser directory. path=$env:PLAYWRIGHT_BROWSERS_PATH"
        return
    }

    Write-Step "Playwright browser directory was not found. Installing Chromium now."
    New-Item -ItemType Directory -Path $script:PlaywrightBrowsersPath -Force | Out-Null
    $env:PLAYWRIGHT_BROWSERS_PATH = $script:PlaywrightBrowsersPath
    & $script:ProjectPythonPath -m playwright install chromium
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to install Playwright Chromium. Run script A first."
    }
}

<#
.SYNOPSIS
Set safer Playwright defaults for Windows source-only runs.

.DESCRIPTION
The application defaults PLAYWRIGHT_BROWSER_CHANNEL to chrome. That is fine for
development, but teammates who only receive the source may not have Chrome
installed. When .env does not set this variable explicitly, this helper clears it
so the app starts directly with the Playwright Chromium downloaded by script A.
#>
function Ensure-WindowsFriendlyPlaywrightDefaults {
    $browserChannel = [System.Environment]::GetEnvironmentVariable("PLAYWRIGHT_BROWSER_CHANNEL", "Process")
    if ($browserChannel -and $browserChannel.Trim()) {
        Write-Step "Keeping explicit PLAYWRIGHT_BROWSER_CHANNEL from .env. value=$browserChannel"
        return
    }

    [System.Environment]::SetEnvironmentVariable("PLAYWRIGHT_BROWSER_CHANNEL", "", "Process")
    Write-Step "PLAYWRIGHT_BROWSER_CHANNEL is not set. Defaulting to Playwright Chromium."
}

<#
.SYNOPSIS
Run the same startup flow as scripts/start.sh in a Windows-friendly way.

.DESCRIPTION
The steps are:
1. wait for the database
2. run Alembic migrations
3. start uvicorn

Each step stops immediately on failure so the user sees the first clear error.
#>
function Start-ApplicationLikeUnixScript {
    Write-Step "Waiting for database readiness"
    & $script:ProjectPythonPath -m app.cli.wait_for_db
    if ($LASTEXITCODE -ne 0) {
        throw "Database readiness check failed."
    }

    Write-Step "Running Alembic migrations"
    & $script:ProjectPythonPath -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) {
        throw "Alembic migration failed."
    }

    Write-Step "Starting FastAPI service. host=$env:APP_HOST port=$env:APP_PORT"
    & $script:ProjectPythonPath -m uvicorn app.main:app --host $env:APP_HOST --port $env:APP_PORT
    if ($LASTEXITCODE -ne 0) {
        throw "Uvicorn failed to start."
    }
}

Set-Location $script:RepoRoot
Sync-ProcessPath
Add-PortableFfmpegToPath | Out-Null

if (-not (Test-ExternalCommand -Name "ffmpeg") -or -not (Test-ExternalCommand -Name "ffprobe")) {
    throw "ffmpeg/ffprobe were not found. Run scripts/windows/install_ffmpeg_playwright.ps1 first."
}

$pythonLauncher = Get-PythonLauncher
if ($null -eq $pythonLauncher) {
    throw "Python 3.11+ was not found. Install Python first, then run this script again."
}

Ensure-ProjectVenv -PythonLauncher $pythonLauncher
Install-ProjectRequirements
Ensure-PlaywrightBrowsers
Import-DotEnvFile -Path $script:DotEnvPath
Ensure-WindowsFriendlyPlaywrightDefaults
Assert-RequiredEnvironmentVariables
Start-ApplicationLikeUnixScript
