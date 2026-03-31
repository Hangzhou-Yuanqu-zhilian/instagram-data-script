<#
.SYNOPSIS
为 Windows 本地运行准备 `ffmpeg` 与 Playwright 浏览器依赖。

.DESCRIPTION
该脚本面向“直接拿源码运行”的运营或同事机器，负责准备三类运行时前置条件：
1. 检查系统级 Python 启动器；若缺失，尝试通过 `winget` 安装 Python 3.11；
2. 检查 `ffmpeg` / `ffprobe`；若缺失，尝试通过 `winget` 安装；
3. 使用一个仓库内的临时 Python 环境安装 `playwright`，并把 Chromium 下载到
   当前仓库的 `data\playwright-browsers` 目录。

脚本是幂等的：已安装的依赖会被跳过，已存在的 Playwright 浏览器目录会继续复用。
执行完成后，可继续运行 `scripts/windows/setup_venv_and_start.ps1`。
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$script:RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$script:BootstrapRoot = Join-Path $script:RepoRoot ".windows-bootstrap"
$script:BootstrapVenvPath = Join-Path $script:BootstrapRoot "playwright"
$script:BootstrapPythonPath = Join-Path $script:BootstrapVenvPath "Scripts\python.exe"
$script:PlaywrightBrowsersPath = Join-Path $script:RepoRoot "data\playwright-browsers"

<#
.SYNOPSIS
输出统一风格的步骤日志。

.PARAMETER Message
当前步骤对应的说明文本。
#>
function Write-Step {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Message
    )

    Write-Host "[安装] $Message" -ForegroundColor Cyan
}

<#
.SYNOPSIS
把最新的用户级和系统级 PATH 同步到当前 PowerShell 进程。

.DESCRIPTION
`winget` 安装成功后，新的可执行文件目录通常会写入用户或系统 PATH，
但当前 PowerShell 进程不会自动刷新。这里主动重建一次进程级 PATH，
避免刚安装完 `ffmpeg` 后同一个窗口里仍然找不到命令。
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
判断某个外部命令当前是否可用。

.PARAMETER Name
需要检测的命令名，例如 `ffmpeg` 或 `winget`。

.OUTPUTS
若命令存在，返回 `$true`；否则返回 `$false`。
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
验证某个 Python 启动方式是否满足项目最低版本要求。

.PARAMETER FilePath
Python 可执行文件或启动器命令，例如 `py`、`python`。

.PARAMETER PrefixArguments
调用 Python 前需要附加的固定参数，例如 `-3.11`。

.OUTPUTS
若该调用方式可用且 Python 版本不低于 3.11，返回 `$true`。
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
获取当前机器上可用于创建虚拟环境的 Python 启动方式。

.DESCRIPTION
优先选择 `py -3.11`，其次回退到 `py -3`、`python`、`python3`。
如果全部不可用，返回 `$null`，交由上游决定是否自动安装 Python。

.OUTPUTS
返回一个包含 `FilePath` 与 `PrefixArguments` 的对象；若未找到则返回 `$null`。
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
通过 `winget` 安装一个外部软件包。

.DESCRIPTION
不同机器上的包 ID 可能略有差异，因此这里允许传入多个候选 ID，
脚本会按顺序尝试，直到某一个安装成功。

.PARAMETER DisplayName
当前正在安装的软件名称，用于输出可读日志。

.PARAMETER PackageIds
可供尝试的 `winget` 包 ID 列表。
#>
function Install-WingetPackage {
    param(
        [Parameter(Mandatory = $true)]
        [string]$DisplayName,

        [Parameter(Mandatory = $true)]
        [string[]]$PackageIds
    )

    if (-not (Test-ExternalCommand -Name "winget")) {
        throw "当前机器未找到 winget，无法自动安装 $DisplayName。请先安装 App Installer，或改为手工安装。"
    }

    foreach ($packageId in $PackageIds) {
        Write-Step "尝试通过 winget 安装 $DisplayName。 id=$packageId"
        try {
            & winget install --id $packageId --exact --accept-package-agreements --accept-source-agreements
            if ($LASTEXITCODE -eq 0) {
                Sync-ProcessPath
                return
            }
        }
        catch {
            Write-Warning "winget 安装失败，准备尝试下一个包 ID。 id=$packageId error=$($_.Exception.Message)"
        }
    }

    throw "自动安装 $DisplayName 失败，已尝试这些包 ID：$($PackageIds -join ', ')"
}

<#
.SYNOPSIS
从 `requirements.txt` 提取项目当前锁定的 Playwright 版本。

.OUTPUTS
如果找到 `playwright==x.y.z`，返回对应版本号；否则返回空字符串。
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
确保仓库内的 Playwright Chromium 已下载完成。

.DESCRIPTION
该步骤会创建一个仅用于“下载浏览器”的临时虚拟环境，避免把项目主虚拟环境
和运行时下载逻辑耦合在一起。浏览器文件统一放在 `data\playwright-browsers`，
后续脚本 B 会复用同一路径启动项目。

.PARAMETER PythonLauncher
创建临时虚拟环境时所使用的系统 Python 启动方式。
#>
function Ensure-PlaywrightBrowsers {
    param(
        [Parameter(Mandatory = $true)]
        [pscustomobject]$PythonLauncher
    )

    Write-Step "准备 Playwright Chromium 浏览器目录。 path=$script:PlaywrightBrowsersPath"
    New-Item -ItemType Directory -Path $script:BootstrapRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $script:PlaywrightBrowsersPath -Force | Out-Null

    if (-not (Test-Path $script:BootstrapPythonPath)) {
        Write-Step "创建用于下载 Playwright 浏览器的临时虚拟环境。 path=$script:BootstrapVenvPath"
        & $PythonLauncher.FilePath @($PythonLauncher.PrefixArguments + @("-m", "venv", $script:BootstrapVenvPath))
        if ($LASTEXITCODE -ne 0) {
            throw "创建 Playwright 临时虚拟环境失败。"
        }
    }

    $playwrightVersion = Get-PlaywrightVersionFromRequirements
    $playwrightSpec = if ($playwrightVersion) { "playwright==$playwrightVersion" } else { "playwright" }

    Write-Step "安装 Playwright Python 包。 package=$playwrightSpec"
    & $script:BootstrapPythonPath -m pip install --upgrade pip
    & $script:BootstrapPythonPath -m pip install $playwrightSpec

    $env:PLAYWRIGHT_BROWSERS_PATH = $script:PlaywrightBrowsersPath
    Write-Step "下载 Playwright Chromium。 PLAYWRIGHT_BROWSERS_PATH=$env:PLAYWRIGHT_BROWSERS_PATH"
    & $script:BootstrapPythonPath -m playwright install chromium
    if ($LASTEXITCODE -ne 0) {
        throw "Playwright Chromium 下载失败。"
    }
}

Set-Location $script:RepoRoot
Sync-ProcessPath

$pythonLauncher = Get-PythonLauncher
if ($null -eq $pythonLauncher) {
    Install-WingetPackage -DisplayName "Python 3.11" -PackageIds @(
        "Python.Python.3.11",
        "Python.Python.3.12"
    )
    $pythonLauncher = Get-PythonLauncher
}

if ($null -eq $pythonLauncher) {
    throw "未找到可用的 Python 3.11+。请先手工安装 Python 后重试。"
}

if (-not (Test-ExternalCommand -Name "ffmpeg") -or -not (Test-ExternalCommand -Name "ffprobe")) {
    Install-WingetPackage -DisplayName "FFmpeg" -PackageIds @(
        "Gyan.FFmpeg",
        "Gyan.FFmpeg.Shared",
        "BtbN.FFmpeg.GPL"
    )
}

Sync-ProcessPath
if (-not (Test-ExternalCommand -Name "ffmpeg") -or -not (Test-ExternalCommand -Name "ffprobe")) {
    throw "FFmpeg 安装后仍未在 PATH 中找到 ffmpeg/ffprobe，请重新打开 PowerShell 后重试。"
}

Ensure-PlaywrightBrowsers -PythonLauncher $pythonLauncher

Write-Step "脚本 A 执行完成。下一步请运行 scripts/windows/setup_venv_and_start.ps1"
