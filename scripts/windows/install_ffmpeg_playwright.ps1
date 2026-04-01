<#
.SYNOPSIS
Install ffmpeg and Playwright prerequisites for Windows local runs.

.DESCRIPTION
This script is the Windows "script A" for teammates who run the project from source.
It tries to:
1. Find a usable Python 3.11+ launcher and install Python with winget if missing.
2. Find ffmpeg and ffprobe and install FFmpeg with winget if missing.
3. Create a small bootstrap venv and download Playwright Chromium into
   data\playwright-browsers inside the repository.

The file is intentionally ASCII-only so it can be parsed safely by Windows
PowerShell 5.1 on machines that do not default to UTF-8.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$script:RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$script:BootstrapRoot = Join-Path $script:RepoRoot ".windows-bootstrap"
$script:DownloadRoot = Join-Path $script:BootstrapRoot "downloads"
$script:BootstrapVenvPath = Join-Path $script:BootstrapRoot "playwright"
$script:BootstrapPythonPath = Join-Path $script:BootstrapVenvPath "Scripts\python.exe"
$script:PlaywrightBrowsersPath = Join-Path $script:RepoRoot "data\playwright-browsers"
$script:PortableFfmpegRoot = Join-Path $script:BootstrapRoot "ffmpeg"
$script:PortableFfmpegBinPath = Join-Path $script:PortableFfmpegRoot "bin"
$script:PythonInstallerUrl = "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe"
$script:PythonInstallerPath = Join-Path $script:DownloadRoot "python-3.11.9-amd64.exe"
$script:FfmpegZipUrl = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
$script:FfmpegZipPath = Join-Path $script:DownloadRoot "ffmpeg-release-essentials.zip"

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

    Write-Host "[install] $Message" -ForegroundColor Cyan
}

<#
.SYNOPSIS
Refresh the current process PATH from machine and user scope.

.DESCRIPTION
winget may update PATH for future shells only. Refreshing PATH here lets the
same PowerShell window discover newly installed tools without reopening it.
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
Download a file to disk.

.PARAMETER Uri
Source URL.

.PARAMETER DestinationPath
Local file path to write.

.DESCRIPTION
The implementation keeps compatibility with Windows PowerShell 5.1 while still
working on newer PowerShell versions.
#>
function Invoke-DownloadFile {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Uri,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath
    )

    $destinationDirectory = Split-Path -Parent $DestinationPath
    if ($destinationDirectory) {
        New-Item -ItemType Directory -Path $destinationDirectory -Force | Out-Null
    }

    Write-Step "Downloading file. url=$Uri"
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        Invoke-WebRequest -Uri $Uri -OutFile $DestinationPath -UseBasicParsing
    }
    else {
        Invoke-WebRequest -Uri $Uri -OutFile $DestinationPath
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
Command name to look up, such as ffmpeg or winget.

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

.DESCRIPTION
The search prefers py -3.11, then py -3, then python, then python3. The first
launcher that resolves to Python 3.11+ is returned.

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
Install a tool through winget by trying multiple package ids.

.DESCRIPTION
Package ids may differ across machines or sources. The script tries each id
until one succeeds, then refreshes PATH so the current shell can see it.

.PARAMETER DisplayName
Friendly package name used in logs and errors.

.PARAMETER PackageIds
Candidate winget package ids to try in order.
#>
function Install-WingetPackage {
    param(
        [Parameter(Mandatory = $true)]
        [string]$DisplayName,

        [Parameter(Mandatory = $true)]
        [string[]]$PackageIds
    )

    if (-not (Test-ExternalCommand -Name "winget")) {
        throw "winget was not found. Please install App Installer first, or install $DisplayName manually."
    }

    foreach ($packageId in $PackageIds) {
        Write-Step "Trying winget install for $DisplayName. id=$packageId"
        try {
            & winget install --id $packageId --exact --accept-package-agreements --accept-source-agreements
            if ($LASTEXITCODE -eq 0) {
                Sync-ProcessPath
                return
            }
        }
        catch {
            Write-Warning "winget install failed. Trying next package id. id=$packageId error=$($_.Exception.Message)"
        }
    }

    throw "Automatic install failed for $DisplayName. Tried package ids: $($PackageIds -join ', ')"
}

<#
.SYNOPSIS
Install Python for the current user without winget.

.DESCRIPTION
The official Python Windows documentation supports silent installs by passing
/quiet and name=value options to the python.org installer. This fallback avoids
requiring App Installer on operator machines.
#>
function Install-PythonWithoutWinget {
    Invoke-DownloadFile -Uri $script:PythonInstallerUrl -DestinationPath $script:PythonInstallerPath

    Write-Step "Running the official Python installer in quiet mode."
    $arguments = @(
        "/quiet",
        "InstallAllUsers=0",
        "PrependPath=1",
        "Include_pip=1",
        "Include_launcher=1",
        "Include_test=0",
        "SimpleInstall=1"
    )
    $process = Start-Process -FilePath $script:PythonInstallerPath -ArgumentList $arguments -PassThru -Wait
    if ($process.ExitCode -ne 0) {
        throw "The Python installer exited with code $($process.ExitCode)."
    }

    Sync-ProcessPath
}

<#
.SYNOPSIS
Install a repository-local portable FFmpeg without winget.

.DESCRIPTION
FFmpeg is only needed by this repository. When winget is unavailable, downloading
the portable essentials zip is less fragile than requiring a system-wide install.
The extracted bin directory is stored under .windows-bootstrap\ffmpeg and both
scripts know how to reuse it later.
#>
function Install-PortableFfmpeg {
    Invoke-DownloadFile -Uri $script:FfmpegZipUrl -DestinationPath $script:FfmpegZipPath

    $extractRoot = Join-Path $script:PortableFfmpegRoot "extract"
    if (Test-Path $script:PortableFfmpegRoot) {
        Remove-Item -Path $script:PortableFfmpegRoot -Recurse -Force
    }

    New-Item -ItemType Directory -Path $extractRoot -Force | Out-Null
    Write-Step "Extracting portable FFmpeg archive. path=$script:FfmpegZipPath"
    Expand-Archive -Path $script:FfmpegZipPath -DestinationPath $extractRoot -Force

    $sourceBinDirectory = Get-PortableFfmpegBinDirectory
    if ($null -eq $sourceBinDirectory) {
        throw "Portable FFmpeg extraction finished, but ffmpeg.exe or ffprobe.exe was not found."
    }

    New-Item -ItemType Directory -Path $script:PortableFfmpegBinPath -Force | Out-Null
    Copy-Item -Path (Join-Path $sourceBinDirectory "*") -Destination $script:PortableFfmpegBinPath -Recurse -Force
    Remove-Item -Path $extractRoot -Recurse -Force
    Add-PortableFfmpegToPath | Out-Null
}

<#
.SYNOPSIS
Read the pinned Playwright version from requirements.txt.

.OUTPUTS
Returns the version from playwright==x.y.z, or an empty string when not found.
#>
function Get-PlaywrightVersionFromRequirements {
    $requirementsPath = Join-Path $script:RepoRoot "requirements.txt"
    if (-not (Test-Path $requirementsPath)) {
        return ""
    }

    foreach ($line in Get-Content -Path $requirementsPath -Encoding UTF8) {
        $trimmed = $line.Trim()
        if ($trimmed -match "^playwright==(.+)$") {
            return $Matches[1].Trim()
        }
    }

    return ""
}

<#
.SYNOPSIS
Ensure that Playwright Chromium is downloaded into the repository.

.DESCRIPTION
The project runtime venv should stay focused on the app itself. This helper uses
a small bootstrap venv only for downloading browsers, then stores them in
data\playwright-browsers so script B can reuse the same files.

.PARAMETER PythonLauncher
System Python launcher used to create the bootstrap venv.
#>
function Ensure-PlaywrightBrowsers {
    param(
        [Parameter(Mandatory = $true)]
        [pscustomobject]$PythonLauncher
    )

    Write-Step "Preparing Playwright browser directory. path=$script:PlaywrightBrowsersPath"
    New-Item -ItemType Directory -Path $script:BootstrapRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $script:PlaywrightBrowsersPath -Force | Out-Null

    if (-not (Test-Path $script:BootstrapPythonPath)) {
        Write-Step "Creating bootstrap venv for Playwright downloads. path=$script:BootstrapVenvPath"
        & $PythonLauncher.FilePath @($PythonLauncher.PrefixArguments + @("-m", "venv", $script:BootstrapVenvPath))
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to create the Playwright bootstrap venv."
        }
    }

    $playwrightVersion = Get-PlaywrightVersionFromRequirements
    $playwrightSpec = if ($playwrightVersion) { "playwright==$playwrightVersion" } else { "playwright" }

    Write-Step "Installing Playwright package into bootstrap venv. package=$playwrightSpec"
    & $script:BootstrapPythonPath -m pip install --upgrade pip
    & $script:BootstrapPythonPath -m pip install $playwrightSpec

    $env:PLAYWRIGHT_BROWSERS_PATH = $script:PlaywrightBrowsersPath
    Write-Step "Installing Playwright Chromium. PLAYWRIGHT_BROWSERS_PATH=$env:PLAYWRIGHT_BROWSERS_PATH"
    & $script:BootstrapPythonPath -m playwright install chromium
    if ($LASTEXITCODE -ne 0) {
        throw "Playwright Chromium download failed."
    }
}

Set-Location $script:RepoRoot
Sync-ProcessPath
Add-PortableFfmpegToPath | Out-Null

$pythonLauncher = Get-PythonLauncher
if ($null -eq $pythonLauncher) {
    if (Test-ExternalCommand -Name "winget") {
        Install-WingetPackage -DisplayName "Python 3.11" -PackageIds @(
            "Python.Python.3.11",
            "Python.Python.3.12"
        )
    }
    else {
        Install-PythonWithoutWinget
    }
    $pythonLauncher = Get-PythonLauncher
}

if ($null -eq $pythonLauncher) {
    throw "Python 3.11+ was not found after install. Please install Python manually and run this script again."
}

if (-not (Test-ExternalCommand -Name "ffmpeg") -or -not (Test-ExternalCommand -Name "ffprobe")) {
    if (Test-ExternalCommand -Name "winget") {
        Install-WingetPackage -DisplayName "FFmpeg" -PackageIds @(
            "Gyan.FFmpeg",
            "Gyan.FFmpeg.Shared",
            "BtbN.FFmpeg.GPL"
        )
    }
    else {
        Install-PortableFfmpeg
    }
}

Sync-ProcessPath
Add-PortableFfmpegToPath | Out-Null
if (-not (Test-ExternalCommand -Name "ffmpeg") -or -not (Test-ExternalCommand -Name "ffprobe")) {
    throw "FFmpeg is still unavailable after installation. Reopen PowerShell and try again."
}

Ensure-PlaywrightBrowsers -PythonLauncher $pythonLauncher

Write-Step "Script A finished. Next run scripts/windows/setup_venv_and_start.ps1"
