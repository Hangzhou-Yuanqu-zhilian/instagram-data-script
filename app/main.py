"""FastAPI 应用入口。

该模块同时提供三类能力：
1. JSON API，用于账号管理、浏览器状态查询和触发抓取任务；
2. 服务端渲染页面，用于查看同步状态与帖子详情；
3. 媒体访问代理，用于把对象存储中的图片和视频安全暴露给前端。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import AsyncIterator

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from minio.error import S3Error
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_db_session
from app.logging_utils import configure_logging
from app.models import Account, CrawlRun, MediaItem, Post
from app.schemas import AccountCreate, AccountRead, BrowserSessionRead
from app.services.browser import BrowserSessionError, InstagramLoginTimeoutError, get_browser_session_service
from app.services.exporter import AccountExporter
from app.services.storage import ObjectStorage
from app.services.sync import SyncManager
from app.services.task_progress import TaskProgressBus, TaskProgressReporter
from app.utils import compact_text

settings = get_settings()
configure_logging(settings)
logger = logging.getLogger(__name__)
templates = Jinja2Templates(directory="app/templates")

sync_manager = SyncManager()
storage = ObjectStorage()
browser_session_service = get_browser_session_service()
task_progress_bus = TaskProgressBus()
account_exporter = AccountExporter(storage=storage)
STATIC_VERSION = "20260401-sse-2"


@asynccontextmanager
async def lifespan(_: FastAPI):
    """在应用生命周期内拉起并关闭 Playwright 浏览器。"""

    try:
        storage.ensure_bucket()
    except S3Error as exc:
        logger.warning("应用启动时未能同步对象存储桶状态。 error=%s", exc)

    try:
        sync_manager.recover_interrupted_runs()
    except Exception as exc:  # noqa: BLE001
        logger.warning("应用启动时未能恢复中断的同步状态。 error=%s", exc)

    try:
        await browser_session_service.start()
    except BrowserSessionError as exc:
        logger.warning("应用启动时未能自动拉起 Playwright 浏览器。 error=%s", exc)

    try:
        yield
    finally:
        await browser_session_service.shutdown()


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.mount("/static", StaticFiles(directory="app/static"), name="static")


def _account_summary(session: Session, account_id: int) -> dict[str, int]:
    """聚合账号维度的帖子与失败统计。"""

    total_posts = session.scalar(select(func.count(Post.id)).where(Post.account_id == account_id)) or 0
    failed_posts = session.scalar(
        select(func.count(Post.id)).where(Post.account_id == account_id, Post.crawl_status == "failed")
    ) or 0
    completed_posts = session.scalar(
        select(func.count(Post.id)).where(Post.account_id == account_id, Post.crawl_status == "completed")
    ) or 0
    return {
        "total_posts": total_posts,
        "failed_posts": failed_posts,
        "completed_posts": completed_posts,
    }


def _serialize_post(post: Post) -> dict[str, object]:
    """把帖子模型转换成模板更易消费的结构。"""

    preview_media = next((item for item in post.media_items if item.preview_url or item.object_key), None)
    return {
        "id": post.id,
        "shortcode": post.shortcode,
        "caption": post.caption,
        "caption_excerpt": compact_text(post.caption),
        "like_count": post.like_count,
        "storage_url": post.storage_url,
        "cover_url": post.cover_url,
        "video_url": post.video_url,
        "published_at": post.published_at,
        "post_type": post.post_type,
        "media_count": post.media_count,
        "crawl_status": post.crawl_status,
        "last_error": post.last_error,
        "preview_path": (
            post.cover_url
            or post.storage_url
            or (
                storage.build_access_url(post.id, preview_media.id, preview_media.object_key)
                if preview_media and preview_media.object_key
                else preview_media.preview_url
                if preview_media
                else None
            )
        ),
    }


def _serialize_media(media: MediaItem) -> dict[str, object]:
    """把媒体项模型转换成页面和接口共用的数据。"""

    return {
        "id": media.id,
        "position": media.position,
        "media_type": media.media_type,
        "upload_status": media.upload_status,
        "object_key": media.object_key,
        "source_url": media.source_url,
        "preview_url": storage.build_access_url(media.post_id, media.id, media.object_key)
        if media.object_key
        else media.preview_url,
        "mime_type": media.mime_type,
        "file_size": media.file_size,
    }


async def _build_browser_session_response() -> BrowserSessionRead:
    """构建模板和接口共用的浏览器会话状态。"""

    return BrowserSessionRead.model_validate(await browser_session_service.get_status())


def _require_account(session: Session, account_id: int) -> Account:
    """读取账号并在不存在时直接抛出 404。"""

    account = session.get(Account, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    return account


async def _stream_task_events(task_id: str) -> AsyncIterator[str]:
    """把任务事件包装成 SSE 响应体。"""

    try:
        async for event in task_progress_bus.subscribe(task_id):
            yield task_progress_bus.encode_sse(event)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


async def _run_export_task(account_id: int, reporter: TaskProgressReporter) -> None:
    """在后台执行账号导出，并持续上报阶段与结果。"""

    try:
        await reporter.started("导出任务已创建，准备扫描账号数据。")
        summary = await account_exporter.export_account(account_id, reporter)
        await reporter.completed(
            f"导出完成，文件已写入 {summary.export_root}。",
            export_root=summary.export_root,
            summary={
                "post_count": summary.post_count,
                "media_success_count": summary.media_success_count,
                "media_failed_count": summary.media_failed_count,
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("账号导出失败。 account_id=%s error=%s", account_id, exc)
        await reporter.failed(f"导出失败：{exc}", reason="export_failed")


@app.get("/", response_class=HTMLResponse)
async def home(request: Request, session: Session = Depends(get_db_session)) -> HTMLResponse:
    """渲染账号总览页。"""

    logger.info("收到首页请求。 path=%s", request.url.path)
    accounts = session.scalars(select(Account).order_by(desc(Account.updated_at))).all()
    latest_runs: dict[int, CrawlRun] = {}
    for run in session.scalars(select(CrawlRun).order_by(desc(CrawlRun.started_at)).limit(24)).all():
        latest_runs.setdefault(run.account_id, run)
    account_rows = []
    for account in accounts:
        summary = _account_summary(session, account.id)
        account_rows.append(
            {
                "account": account,
                "summary": summary,
                "latest_run": latest_runs.get(account.id),
                "is_running": sync_manager.is_running(account.id),
            }
        )
    return templates.TemplateResponse(
        request=request,
        name="home.html",
        context={
            "request": request,
            "app_name": settings.app_name,
            "static_version": STATIC_VERSION,
            "account_rows": account_rows,
            "browser_session": await _build_browser_session_response(),
            "now": datetime.utcnow(),
        },
    )


@app.get("/accounts/{account_id}", response_class=HTMLResponse)
async def account_detail(
    request: Request,
    account_id: int,
    status: str | None = Query(default=None),
    post_id: int | None = Query(default=None),
    session: Session = Depends(get_db_session),
) -> HTMLResponse:
    """渲染单账号的抓取工作台。"""

    logger.info("收到账号详情页请求。 account_id=%s status=%s post_id=%s", account_id, status, post_id)
    account = session.scalar(
        select(Account)
        .where(Account.id == account_id)
        .options(selectinload(Account.posts).selectinload(Post.media_items), selectinload(Account.crawl_runs))
    )
    if not account:
        raise HTTPException(status_code=404, detail="账号不存在")

    posts_query = select(Post).where(Post.account_id == account.id).options(selectinload(Post.media_items))
    if status:
        posts_query = posts_query.where(Post.crawl_status == status)
    posts = session.scalars(posts_query.order_by(desc(Post.published_at), desc(Post.created_at))).all()

    selected_post = None
    if post_id:
        selected_post = next((post for post in posts if post.id == post_id), None)
    if selected_post is None and posts:
        selected_post = posts[0]

    summary = _account_summary(session, account.id)
    background_post = next((post for post in posts if post.media_items), None)
    background_media = next(iter(background_post.media_items), None) if background_post else None

    return templates.TemplateResponse(
        request=request,
        name="account_detail.html",
        context={
            "request": request,
            "app_name": settings.app_name,
            "static_version": STATIC_VERSION,
            "account": account,
            "summary": summary,
            "posts": [_serialize_post(post) for post in posts],
            "selected_post": selected_post,
            "selected_media": [_serialize_media(item) for item in selected_post.media_items] if selected_post else [],
            "runs": sorted(account.crawl_runs, key=lambda run: run.started_at, reverse=True)[:8],
            "status_filter": status,
            "is_running": sync_manager.is_running(account.id),
            "browser_session": await _build_browser_session_response(),
            "background_path": background_post.cover_url
            if background_post and background_post.cover_url
            else background_post.storage_url
            if background_post and background_post.storage_url
            else storage.build_access_url(background_post.id, background_media.id, background_media.object_key)
            if background_post and background_media and background_media.object_key
            else None,
        },
    )


@app.post("/accounts", response_class=RedirectResponse)
def create_account_form(
    username: str = Form(...),
    session: Session = Depends(get_db_session),
) -> RedirectResponse:
    """处理页面表单提交的账号创建请求。"""

    logger.info("收到页面账号创建请求。 username=%s", username.strip())
    payload = AccountCreate(username=username.strip(), mode="session")
    account = session.scalar(select(Account).where(Account.username == payload.username))
    if account is None:
        account = Account(username=payload.username, mode=payload.mode)
        session.add(account)
    else:
        account.mode = "session"
    session.commit()
    logger.info("页面账号创建完成。 username=%s account_id=%s", payload.username, account.id)
    return RedirectResponse(url=f"/accounts/{account.id}", status_code=303)


@app.post("/accounts/{account_id}/crawl", response_class=RedirectResponse)
async def trigger_crawl_form(account_id: int, session: Session = Depends(get_db_session)) -> RedirectResponse:
    """从页面触发同步任务。"""

    _require_account(session, account_id)
    sync_manager.trigger(account_id)
    logger.info("收到页面同步触发请求。 account_id=%s", account_id)
    return RedirectResponse(url=f"/accounts/{account_id}", status_code=303)


@app.post("/api/accounts", response_model=AccountRead)
def create_account(payload: AccountCreate, session: Session = Depends(get_db_session)) -> Account:
    """创建或更新抓取账号。"""

    logger.info("收到 API 账号创建请求。 username=%s", payload.username)
    account = session.scalar(select(Account).where(Account.username == payload.username))
    if account is None:
        account = Account(username=payload.username, mode="session")
        session.add(account)
    else:
        account.mode = "session"
    session.commit()
    session.refresh(account)
    logger.info("API 账号创建完成。 username=%s account_id=%s", payload.username, account.id)
    return account


@app.post("/api/accounts/{account_id}/crawl")
async def trigger_crawl_api(account_id: int, session: Session = Depends(get_db_session)) -> dict[str, object]:
    """通过 API 触发后台抓取任务。

    该接口只负责创建任务并立即返回 `task_id`，真正的登录等待与抓取逻辑
    都在后台异步执行，前端通过 SSE 实时追踪进度。
    """

    account = _require_account(session, account_id)
    task = await task_progress_bus.create_task("crawl", account_id, f"抓取 @{account.username}")
    reporter = TaskProgressReporter(task_progress_bus, task.task_id)
    accepted = sync_manager.trigger(account_id, reporter=reporter)
    logger.info("收到 API 同步触发请求。 account_id=%s accepted=%s task_id=%s", account_id, accepted, task.task_id)
    return {"accepted": accepted, "account_id": account_id, "task_id": task.task_id, "task_type": "crawl"}


@app.post("/api/accounts/{account_id}/export")
async def trigger_export_api(account_id: int, session: Session = Depends(get_db_session)) -> dict[str, object]:
    """通过 API 创建账号导出任务并返回任务标识。"""

    account = _require_account(session, account_id)
    task = await task_progress_bus.create_task("export", account_id, f"导出 @{account.username}")
    reporter = TaskProgressReporter(task_progress_bus, task.task_id)
    asyncio.create_task(_run_export_task(account_id, reporter))
    logger.info("收到 API 导出请求。 account_id=%s task_id=%s", account_id, task.task_id)
    return {"account_id": account_id, "task_id": task.task_id, "task_type": "export"}


@app.get("/api/tasks/{task_id}/events")
async def task_events(task_id: str) -> StreamingResponse:
    """返回指定任务的 SSE 事件流。"""

    task = await task_progress_bus.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return StreamingResponse(
        _stream_task_events(task_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/browser-session", response_model=BrowserSessionRead)
async def get_browser_session() -> BrowserSessionRead:
    """返回 Playwright 浏览器与 Instagram 登录态状态。"""

    logger.info("收到浏览器会话状态读取请求。")
    return await _build_browser_session_response()


@app.post("/api/browser-session/open-login", response_model=BrowserSessionRead)
async def open_browser_login() -> BrowserSessionRead:
    """打开并聚焦 Instagram 登录页。"""

    try:
        await browser_session_service.open_instagram_login(focus=True)
    except BrowserSessionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return await _build_browser_session_response()


@app.get("/api/accounts/{account_id}", response_model=AccountRead)
def get_account(account_id: int, session: Session = Depends(get_db_session)) -> Account:
    """返回账号摘要信息。"""

    logger.info("收到账号摘要读取请求。 account_id=%s", account_id)
    account = session.get(Account, account_id)
    if not account:
        raise HTTPException(status_code=404, detail="账号不存在")
    return account


@app.get("/api/accounts/{account_id}/posts")
def list_posts(account_id: int, status: str | None = Query(default=None), session: Session = Depends(get_db_session)) -> list[dict]:
    """返回指定账号的帖子列表。"""

    logger.info("收到帖子列表读取请求。 account_id=%s status=%s", account_id, status)
    query = select(Post).where(Post.account_id == account_id).options(selectinload(Post.media_items))
    if status:
        query = query.where(Post.crawl_status == status)
    posts = session.scalars(query.order_by(desc(Post.published_at), desc(Post.created_at))).all()
    return [_serialize_post(post) for post in posts]


@app.get("/api/posts/{post_id}")
def get_post(post_id: int, session: Session = Depends(get_db_session)) -> dict[str, object]:
    """返回单个帖子的详情。"""

    logger.info("收到帖子详情读取请求。 post_id=%s", post_id)
    post = session.scalar(select(Post).where(Post.id == post_id).options(selectinload(Post.media_items)))
    if not post:
        raise HTTPException(status_code=404, detail="帖子不存在")
    return {
        "id": post.id,
        "shortcode": post.shortcode,
        "url": post.url,
        "caption": post.caption,
        "like_count": post.like_count,
        "storage_url": post.storage_url,
        "cover_url": post.cover_url,
        "video_url": post.video_url,
        "published_at": post.published_at,
        "post_type": post.post_type,
        "media_count": post.media_count,
        "crawl_status": post.crawl_status,
        "last_error": post.last_error,
        "media_items": [_serialize_media(item) for item in post.media_items],
    }


@app.get("/api/health")
def healthcheck() -> dict[str, str]:
    """提供容器可用的基础健康检查。"""

    logger.debug("收到健康检查请求。")
    return {"status": "ok"}


@app.get("/media/{post_id}/{media_id}")
def get_media(post_id: int, media_id: int, session: Session = Depends(get_db_session)) -> RedirectResponse:
    """把媒体访问请求重定向到最终可访问地址。

    私有桶模式下这里继续返回预签名链接；
    公开桶模式下则直接跳到对象公开地址，兼容历史上已经持久化的 `/media/...` 链接。
    """

    logger.info("收到媒体访问请求。 post_id=%s media_id=%s", post_id, media_id)
    media = session.scalar(select(MediaItem).where(MediaItem.id == media_id, MediaItem.post_id == post_id))
    if not media or not media.object_key:
        raise HTTPException(status_code=404, detail="媒体不存在")
    redirect_url = (
        storage.build_public_object_url(media.object_key)
        if storage.is_public_read_enabled()
        else storage.build_presigned_url(media.object_key)
    )
    logger.info("媒体访问请求已重定向。 post_id=%s media_id=%s object_key=%s target=%s", post_id, media_id, media.object_key, redirect_url)
    return RedirectResponse(url=redirect_url, status_code=307)
