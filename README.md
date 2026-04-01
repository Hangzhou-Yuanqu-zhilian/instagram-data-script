# Ins Script

一个可 Docker 化部署的 Instagram 单用户增量抓取工具，当前核心链路已经切换为：

- FastAPI 后端与本地 Web 工作台
- PostgreSQL 元数据存储
- MinIO 图片 / 视频对象存储
- Playwright 浏览器抓取器
- 自动迁移与一键启动脚本

## 快速开始

1. 安装依赖：

```bash
pip install -r requirements.txt
python3 -m playwright install chromium
```

2. 准备 `.env`：

```env
DATABASE_URL=postgresql+psycopg://postgres:postgres@postgres:5432/ins_script
MINIO_ENDPOINT=192.168.1.11:9000
MINIO_ACCESS_KEY=minio_QaZpZT
MINIO_SECRET_KEY=minio_5pWZyJ
MINIO_BUCKET=instagram-assets
MINIO_PUBLIC_READ=true
MINIO_PUBLIC_BASE_URL=http://192.168.1.11:9000
APP_HOST=0.0.0.0
APP_PORT=8080
APP_BASE_URL=http://127.0.0.1:8080
LOG_LEVEL=INFO
PLAYWRIGHT_HEADLESS=false
PLAYWRIGHT_USER_DATA_DIR=data/playwright
PLAYWRIGHT_DOWNLOADS_DIR=data/downloads
PLAYWRIGHT_LOGIN_WAIT_SECONDS=300
```

3. 启动项目：

```bash
./scripts/start.sh
```

## Windows PowerShell 用法

如果你是把源码直接发给运营同事，而数据库与 MinIO 都已经在服务器端准备好，
可以按下面两步在 Windows PowerShell 中完成本地运行：

1. 运行脚本 A，安装 `ffmpeg` 与 Playwright Chromium：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\windows\install_ffmpeg_playwright.ps1
```

2. 运行脚本 B，创建 `.venv`、安装 Python 依赖，并按 `start.sh` 的等价流程启动服务：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\windows\setup_venv_and_start.ps1
```

说明：

- 脚本 A 会尽量通过 `winget` 自动安装缺失的 Python 3.11 与 FFmpeg。
- 如果机器没有 `winget`，脚本 A 会回退为：下载 Python 官方安装器静默安装，并把 FFmpeg 便携版下载到仓库内的 `.windows-bootstrap\ffmpeg`。
- 脚本 A 会把 Playwright Chromium 下载到仓库内的 `data\playwright-browsers` 目录。
- 脚本 B 会复用上面的浏览器目录，因此两步脚本需要在同一个源码目录下执行。
- 如果 `.env` 没有显式配置 `PLAYWRIGHT_BROWSER_CHANNEL`，脚本 B 会默认使用 Playwright Chromium，不强依赖本机 Chrome。
- 两个 `.ps1` 脚本已改成 ASCII-only，专门规避 Windows PowerShell 5.1 对 UTF-8 无 BOM 脚本的解析兼容问题。
- 由于 `scripts/start.sh` 是 Unix shell 脚本，脚本 B 在 Windows 下会按它的等价步骤启动服务，而不是强依赖 Git Bash。

启动后会自动执行这些步骤：

- 等待 PostgreSQL 就绪
- 执行 `alembic upgrade head`
- 启动 `uvicorn app.main:app`
- 自动拉起 Playwright 浏览器
- 自动在该浏览器中打开本地工作台页面

## MinIO 公开访问说明

- 默认会把 `MINIO_BUCKET` 指向的桶收敛为“匿名可读、不可列目录”的公开模式，适合当前图片 / 视频直接外链访问的用法。
- `MINIO_PUBLIC_BASE_URL` 应填写浏览器真实可访问的对象存储地址；如果不填，程序会退回到 `MINIO_ENDPOINT` 推导公开对象链接。
- 如果后续想切回私有桶模式，可以把 `MINIO_PUBLIC_READ=false`，系统会继续走应用内的 `/media/{post_id}/{media_id}` 代理地址。

## 当前交互方式

新的使用流程不再要求手工粘贴 Cookie，也不再依赖代理池：

1. 启动项目后，Playwright 会自动打开浏览器和本地工作台。
2. 在首页创建一个要抓取的 Instagram 用户名。
3. 进入账号页后点击“开始抓取”。
4. 如果 Playwright 浏览器里尚未登录 Instagram，系统会自动切到 Instagram 登录页。
5. 用户完成登录后，请求会继续执行，随后进入后台抓取流程。

登录态会保存在 `PLAYWRIGHT_USER_DATA_DIR` 对应的浏览器用户目录里，因此重启项目后通常不需要重复登录。
浏览器里手动点击下载的文件会统一保存到 `PLAYWRIGHT_DOWNLOADS_DIR`，默认是仓库内的 `data/downloads`。

## Playwright 说明

- 默认使用有界面的 Chromium，便于用户现场完成 Instagram 登录。
- 如需无头运行，可设置 `PLAYWRIGHT_HEADLESS=true`，但这种模式不适合当前“需要人工登录再继续抓取”的桌面工作流。
- 如果浏览器没有成功拉起，可先确认是否执行过 `python3 -m playwright install chromium`。
- 如需查看浏览器手动下载的视频或图片，默认到 `data/downloads` 目录查找；也可以通过 `PLAYWRIGHT_DOWNLOADS_DIR` 改成其他固定位置。

## 运行检查

- 健康检查：`GET /api/health`
- 浏览器状态：`GET /api/browser-session`
- 首页：`GET /`
- 账号工作台：`GET /accounts/{id}`

## 当前实现边界

- 首版仍然聚焦单账号的帖子增量同步
- 详情抓取目前以浏览器 DOM 为主，优先覆盖正文、图片、视频和常见轮播场景
- 未包含自动定时调度
