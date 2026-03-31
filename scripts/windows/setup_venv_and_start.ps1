<#
.SYNOPSIS
创建项目虚拟环境、安装依赖，并按 Windows 等价流程启动服务。

.DESCRIPTION
该脚本对应源码交付给运营后的“脚本 B”：
1. 创建或复用仓库根目录下的 `.venv`；
2. 按需安装 `requirements.txt` 里的 Python 依赖；
3. 复用脚本 A 下载好的 Playwright 浏览器目录；
4. 按与 `./scripts/start.sh` 等价的步骤执行：
   - 读取 `.env`
   - 等待数据库就绪
   - 执行 Alembic 迁移
   - 启动 `uvicorn app.main:app`

之所以不直接在 PowerShell 中调用 `./scripts/start.sh`，是因为当前 `start.sh`
依赖 Unix shell 与 `.venv/bin/python` 路径布局，在纯 Windows PowerShell
环境下无法稳定运行。这里显式复刻同等流程，确保行为一致。
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$script:RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$script:ProjectVenvPath = Join-Path $script:RepoRoot ".venv"
$script:ProjectPythonPath = Join-Path $script:ProjectVenvPath "Scripts\python.exe"
$script:RequirementsPath = Join-Path $script:RepoRoot "requirements.txt"
$script:RequirementsMarkerPath = Join-Path $script:ProjectVenvPath ".requirements-installed"
$script:DotEnvPath = Join-Path $script:RepoRoot ".env"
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

    Write-Host "[启动] $Message" -ForegroundColor Green
}

<#
.SYNOPSIS
把最新的用户级和系统级 PATH 同步到当前 PowerShell 进程。

.DESCRIPTION
脚本 A 可能刚通过 `winget` 安装过 `ffmpeg` 或 Python。为了允许在同一个
PowerShell 会话里紧接着运行脚本 B，这里会主动刷新当前进程 PATH。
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
需要检测的命令名。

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
Python 可执行文件或启动器命令。

.PARAMETER PrefixArguments
调用 Python 前需要附加的固定参数。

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
获取当前机器上可用的系统 Python 启动方式。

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
创建或复用项目虚拟环境。

.PARAMETER PythonLauncher
用于创建 `.venv` 的系统 Python 启动方式。
#>
function Ensure-ProjectVenv {
    param(
        [Parameter(Mandatory = $true)]
        [pscustomobject]$PythonLauncher
    )

    if (Test-Path $script:ProjectPythonPath) {
        Write-Step "检测到现有虚拟环境，直接复用。 path=$script:ProjectVenvPath"
        return
    }

    Write-Step "创建项目虚拟环境。 path=$script:ProjectVenvPath"
    & $PythonLauncher.FilePath @($PythonLauncher.PrefixArguments + @("-m", "venv", $script:ProjectVenvPath))
    if ($LASTEXITCODE -ne 0) {
        throw "创建项目虚拟环境失败。"
    }
}

<#
.SYNOPSIS
按需安装项目 Python 依赖。

.DESCRIPTION
为避免每次启动都重复跑完整的 `pip install -r requirements.txt`，这里使用一个
简单的标记文件记录“当前虚拟环境是否至少安装过一次与现有 requirements.txt
同版本的依赖”。若 `requirements.txt` 更新过，脚本会自动重新安装。
#>
function Install-ProjectRequirements {
    $needsInstall = $true
    if ((Test-Path $script:RequirementsMarkerPath) -and (Test-Path $script:RequirementsPath)) {
        $markerTime = (Get-Item $script:RequirementsMarkerPath).LastWriteTimeUtc
        $requirementsTime = (Get-Item $script:RequirementsPath).LastWriteTimeUtc
        $needsInstall = $requirementsTime -gt $markerTime
    }

    if (-not $needsInstall) {
        Write-Step "requirements.txt 未变化，跳过重复安装依赖。"
        return
    }

    Write-Step "安装项目 Python 依赖。"
    & $script:ProjectPythonPath -m pip install --upgrade pip
    & $script:ProjectPythonPath -m pip install -r $script:RequirementsPath
    if ($LASTEXITCODE -ne 0) {
        throw "安装 requirements.txt 失败。"
    }

    New-Item -ItemType File -Path $script:RequirementsMarkerPath -Force | Out-Null
}

<#
.SYNOPSIS
把 `.env` 文件中的键值对加载到当前 PowerShell 进程环境变量。

.PARAMETER Path
`.env` 文件路径。

.DESCRIPTION
该解析器只处理当前项目实际使用的简单 `KEY=VALUE` 形式，忽略空行和 `#` 注释。
若值被单引号或双引号包裹，会自动去掉首尾引号。
#>
function Import-DotEnvFile {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    if (-not (Test-Path $Path)) {
        throw "未找到 .env 文件。 path=$Path"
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
校验启动服务前必须存在的关键环境变量。

.DESCRIPTION
该检查与 `scripts/start.sh` 保持一致，目的是在真正连接数据库或启动 Web 服务前，
尽早把 `.env` 缺项暴露出来，避免在更深层才看到含糊报错。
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
            throw "缺少必填环境变量：$name"
        }
    }
}

<#
.SYNOPSIS
确保 Playwright Chromium 已可用。

.DESCRIPTION
优先复用脚本 A 下载到仓库内的浏览器目录；若该目录不存在，则直接使用项目虚拟环境
执行 `python -m playwright install chromium` 进行补装，避免因为漏跑脚本 A
而让服务启动到一半才失败。
#>
function Ensure-PlaywrightBrowsers {
    if (Test-Path $script:PlaywrightBrowsersPath) {
        $env:PLAYWRIGHT_BROWSERS_PATH = $script:PlaywrightBrowsersPath
        Write-Step "复用仓库内的 Playwright 浏览器目录。 path=$env:PLAYWRIGHT_BROWSERS_PATH"
        return
    }

    Write-Step "未发现本地 Playwright 浏览器目录，开始补装 Chromium。"
    New-Item -ItemType Directory -Path $script:PlaywrightBrowsersPath -Force | Out-Null
    $env:PLAYWRIGHT_BROWSERS_PATH = $script:PlaywrightBrowsersPath
    & $script:ProjectPythonPath -m playwright install chromium
    if ($LASTEXITCODE -ne 0) {
        throw "Playwright Chromium 安装失败，请先运行脚本 A。"
    }
}

<#
.SYNOPSIS
为 Windows 本地源码运行补齐 Playwright 的默认配置。

.DESCRIPTION
当前项目配置里，`PLAYWRIGHT_BROWSER_CHANNEL` 默认是 `chrome`。这对日常开发有利，
因为真实 Chrome 更接近日常用户环境；但对“运营拿源码直接运行”的 Windows 场景，
若机器并未安装 Chrome，就会先报一次浏览器通道启动失败再回退。

这里仅在 `.env` 没有显式配置该变量时，主动把它设为空字符串，表示直接使用
脚本 A 下载好的 Playwright Chromium。这样既能减少首次运行噪音，也避免把
“必须先装 Chrome”误解成额外前置条件。
#>
function Ensure-WindowsFriendlyPlaywrightDefaults {
    $browserChannel = [System.Environment]::GetEnvironmentVariable("PLAYWRIGHT_BROWSER_CHANNEL", "Process")
    if ($browserChannel -and $browserChannel.Trim()) {
        Write-Step "检测到 .env 已显式配置浏览器通道，保留现有设置。 PLAYWRIGHT_BROWSER_CHANNEL=$browserChannel"
        return
    }

    [System.Environment]::SetEnvironmentVariable("PLAYWRIGHT_BROWSER_CHANNEL", "", "Process")
    Write-Step "未显式配置浏览器通道，默认使用 Playwright Chromium。"
}

<#
.SYNOPSIS
按与 `scripts/start.sh` 等价的步骤启动应用。

.DESCRIPTION
这里显式执行“等待数据库、跑迁移、启动 uvicorn”三步，以在 Windows PowerShell
下保持与 Unix `start.sh` 相同的行为，同时避免引入 Git Bash 额外依赖。
#>
function Start-ApplicationLikeUnixScript {
    Write-Step "等待数据库就绪。"
    & $script:ProjectPythonPath -m app.cli.wait_for_db
    if ($LASTEXITCODE -ne 0) {
        throw "等待数据库就绪失败。"
    }

    Write-Step "执行 Alembic 数据库迁移。"
    & $script:ProjectPythonPath -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) {
        throw "执行 Alembic 迁移失败。"
    }

    Write-Step "启动 FastAPI 服务。 host=$env:APP_HOST port=$env:APP_PORT"
    & $script:ProjectPythonPath -m uvicorn app.main:app --host $env:APP_HOST --port $env:APP_PORT
    if ($LASTEXITCODE -ne 0) {
        throw "启动 Uvicorn 失败。"
    }
}

Set-Location $script:RepoRoot
Sync-ProcessPath

if (-not (Test-ExternalCommand -Name "ffmpeg") -or -not (Test-ExternalCommand -Name "ffprobe")) {
    throw "当前机器还没有可用的 ffmpeg/ffprobe，请先运行 scripts/windows/install_ffmpeg_playwright.ps1。"
}

$pythonLauncher = Get-PythonLauncher
if ($null -eq $pythonLauncher) {
    throw "未找到可用的 Python 3.11+。请先安装 Python 后再运行此脚本。"
}

Ensure-ProjectVenv -PythonLauncher $pythonLauncher
Install-ProjectRequirements
Ensure-PlaywrightBrowsers
Import-DotEnvFile -Path $script:DotEnvPath
Ensure-WindowsFriendlyPlaywrightDefaults
Assert-RequiredEnvironmentVariables
Start-ApplicationLikeUnixScript
