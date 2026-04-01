"""账号同步编排服务。

该服务负责把“发现帖子 -> 详情抓取 -> 临时下载 -> 上传 MinIO -> 更新数据库”
串成一条稳定的工作流，并在中间记录可恢复的状态。
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_session_factory
from app.domain import CrawledMedia, CrawledPost, DiscoveredPost
from app.models import Account, CrawlRun, MediaItem, Post
from app.services.task_progress import TaskProgressReporter
from app.utils import (
    guess_extension_from_url,
    looks_like_instagram_dash_track,
    normalize_dash_manifest,
    sha256_for_file,
)

logger = logging.getLogger(__name__)

DEFAULT_DOWNLOAD_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
)

if TYPE_CHECKING:
    from app.services.crawler import InstagramCrawler
    from app.services.storage import ObjectStorage


@dataclass(slots=True)
class SyncStats:
    """同步过程中的统计数据。"""

    scanned_posts: int = 0
    new_posts: int = 0
    recovered_posts: int = 0
    failed_posts: int = 0


@dataclass(slots=True)
class MediaProbeResult:
    """`ffprobe` 返回的媒体流摘要。

    Attributes:
        has_video: 目标媒体里是否包含视频流。
        has_audio: 目标媒体里是否包含音频流。
        video_codec: 首个视频流的 codec 名称。
        audio_codec: 首个音频流的 codec 名称。
    """

    has_video: bool = False
    has_audio: bool = False
    video_codec: str | None = None
    audio_codec: str | None = None


def needs_detail_refresh(post: Post) -> bool:
    """判断帖子是否需要重新抓取详情。

    只有在正文缺失、媒体缺失、状态失败或媒体上传不完整时，
    才重新进入详情抓取和对象上传流程，避免重复下载完整帖子。
    另外，如果历史数据里把视频误落成图片封面，这里也会强制重新抓取，
    确保旧错误结果能够被新的抓取逻辑修复。
    """

    if post.crawl_status in {"pending", "failed"}:
        return True
    if not post.caption:
        return True
    if post.media_count == 0 or not post.media_items:
        return True
    if not post.storage_url:
        return True
    if post.post_type == "video" and (not post.video_url or not post.cover_url):
        return True
    if post.post_type == "video" and any(item.media_type == "image" for item in post.media_items):
        return True
    return any(
        item.upload_status != "uploaded"
        or not item.object_key
        or _video_media_requires_repair(item)
        for item in post.media_items
    )


def _video_media_requires_repair(item: MediaItem) -> bool:
    """判断视频媒体记录是否像是历史错误数据。

    我们遇到过“视频帖子被抓成封面图”的场景。为了让这类旧数据在后续同步时能自动修复，
    这里会把“媒体类型是视频，但源地址、对象键或 MIME 明显像图片”的记录视为待修复。
    """

    if item.media_type != "video":
        return False

    source_url = str(item.source_url or "").lower()
    object_key = str(item.object_key or "").lower()
    mime_type = str(item.mime_type or "").lower()
    image_markers = (".jpg", ".jpeg", ".png", ".webp", ".gif")

    if "bytestart=" in source_url or "byteend=" in source_url:
        return True
    if mime_type and not mime_type.startswith("video/"):
        return True
    if item.file_size is not None and item.file_size < 64 * 1024:
        return True
    if any(marker in source_url for marker in image_markers):
        return True
    if any(object_key.endswith(marker) for marker in image_markers):
        return True
    return False


def build_object_key(
    username: str,
    shortcode: str,
    position: int,
    source_url: str,
    media_type: str | None = None,
    content_type: str | None = None,
) -> str:
    """构建 MinIO 对象键。

    优先使用源地址自带的扩展名；如果 Instagram CDN 地址本身没有稳定后缀，
    再结合真实响应头和媒体类型推断，尽量避免把视频对象落成 `.jpg`。
    """

    if media_type == "video":
        return f"instagram/{username}/{shortcode}/{position:02d}.mp4"

    fallback_extension = ".mp4" if media_type == "video" else ".jpg"
    extension = guess_extension_from_url(source_url, fallback="")
    if not extension and content_type:
        extension = mimetypes.guess_extension(content_type.split(";", 1)[0].strip()) or ""
    if not extension:
        extension = fallback_extension
    return f"instagram/{username}/{shortcode}/{position:02d}{extension}"


class SyncManager:
    """管理后台同步任务的调度与执行。"""

    def __init__(self) -> None:
        from app.services.crawler import InstagramCrawler
        from app.services.browser import get_browser_session_service
        from app.services.storage import ObjectStorage

        self._crawler: InstagramCrawler = InstagramCrawler()
        self._browser_service = get_browser_session_service()
        self._storage: ObjectStorage = ObjectStorage()
        self._settings = get_settings()
        self._running_accounts: set[int] = set()
        self._sync_lock = asyncio.Lock()
        logger.info("SyncManager 已初始化。 request_timeout=%ss sync_max_posts=%s", self._settings.request_timeout, self._settings.sync_max_posts)

    def is_running(self, account_id: int) -> bool:
        """返回指定账号当前是否正在同步。"""

        return account_id in self._running_accounts

    def recover_interrupted_runs(self) -> None:
        """恢复上次进程异常中断后残留的运行中状态。

        同步任务依赖进程内的异步任务队列，一旦服务被强制重启，数据库里原本的
        `running` 状态就不再有真实执行体与之对应。这里在启动时把这类残留状态
        统一收口，避免页面长期显示“仍在运行”，也让用户可以直接重新触发同步。
        """

        session_factory = get_session_factory()
        recovery_message = "服务重启前的同步任务已中断，请重新触发同步。"
        with session_factory() as session:
            stale_runs = session.scalars(select(CrawlRun).where(CrawlRun.status == "running")).all()
            stale_accounts = session.scalars(select(Account).where(Account.status == "running")).all()
            if not stale_runs and not stale_accounts:
                return

            ended_at = datetime.now(timezone.utc)
            for run in stale_runs:
                run.status = "failed"
                run.error_summary = run.error_summary or recovery_message
                run.ended_at = run.ended_at or ended_at

            for account in stale_accounts:
                account.status = "idle"
                account.last_error = account.last_error or recovery_message

            session.commit()
            logger.warning(
                "已恢复启动前残留的运行中任务。 stale_runs=%s stale_accounts=%s",
                len(stale_runs),
                len(stale_accounts),
            )

    def trigger(self, account_id: int, reporter: TaskProgressReporter | None = None) -> bool:
        """触发后台同步任务。

        Returns:
            如果任务成功进入后台队列返回 True；
            如果同一账号已有运行中的任务，则返回 False。
        """

        if account_id in self._running_accounts:
            logger.info("同步任务被忽略，因为账号已在运行中。 account_id=%s", account_id)
            if reporter is not None:
                asyncio.create_task(
                    reporter.failed(
                        "该账号已经有抓取任务在执行，无需重复触发。",
                        reason="already_running",
                    )
                )
            return False
        self._running_accounts.add(account_id)
        logger.info("同步任务已加入后台队列。 account_id=%s", account_id)
        asyncio.create_task(self._sync_account(account_id, reporter))
        return True

    async def _sync_account(self, account_id: int, reporter: TaskProgressReporter | None = None) -> None:
        """执行指定账号的一次完整同步。"""

        try:
            async with self._sync_lock:
                logger.info("开始执行账号同步。 account_id=%s", account_id)
                await self._run_sync(account_id, reporter)
        finally:
            self._running_accounts.discard(account_id)
            logger.info("账号同步任务已结束并释放运行标记。 account_id=%s", account_id)

    async def _run_sync(self, account_id: int, reporter: TaskProgressReporter | None = None) -> None:
        """同步账号并写入运行记录。"""

        session_factory = get_session_factory()
        with session_factory() as session:
            account = session.get(Account, account_id)
            if not account:
                logger.warning("同步开始前未找到账号，任务直接结束。 account_id=%s", account_id)
                if reporter is not None:
                    await reporter.failed("账号不存在，无法开始抓取。", reason="missing_account")
                return
            run = CrawlRun(account_id=account.id, mode=account.mode, status="running")
            account.status = "running"
            account.last_error = None
            session.add(run)
            session.commit()
            session.refresh(run)
            logger.info("已创建同步运行记录。 account_id=%s run_id=%s mode=%s", account.id, run.id, account.mode)
            if reporter is not None:
                await reporter.started(f"已创建 @{account.username} 的抓取任务。")
                await reporter.stage("login", "正在检查 Instagram 登录状态。", username=account.username)

        await self._browser_service.ensure_logged_in(wait_for_user=True)

        if reporter is not None:
            await reporter.stage("discover", "登录检查完成，开始加载账号帖子列表。")

        stats = SyncStats()
        try:
            with session_factory() as session:
                account = session.get(Account, account_id)
                if not account:
                    logger.warning("同步执行阶段账号已不存在，任务提前结束。 account_id=%s", account_id)
                    if reporter is not None:
                        await reporter.failed("账号在执行阶段已被删除，任务终止。", reason="missing_account")
                    return
                discovered_posts = await self._crawler.fetch_profile_posts(account.username, account.mode)
                stats.scanned_posts = len(discovered_posts)
                if reporter is not None:
                    await reporter.progress(
                        0,
                        len(discovered_posts),
                        "post",
                        f"已发现 {len(discovered_posts)} 条帖子，开始抓取详情。",
                        username=account.username,
                    )
                logger.info("开始处理发现的帖子列表。 account_id=%s username=%s count=%s", account.id, account.username, len(discovered_posts))
                for index, discovered in enumerate(discovered_posts, start=1):
                    await self._upsert_post(session, account, discovered, stats, reporter=reporter, item_index=index, total_items=len(discovered_posts))
                account.status = "idle"
                account.last_crawled_at = datetime.now(timezone.utc)
                self._finalize_run(session, run.id, "completed", stats, None)
                session.commit()
                if reporter is not None:
                    await reporter.completed(
                        f"抓取完成：共处理 {stats.scanned_posts} 条帖子。",
                        summary={
                            "scanned_posts": stats.scanned_posts,
                            "new_posts": stats.new_posts,
                            "recovered_posts": stats.recovered_posts,
                            "failed_posts": stats.failed_posts,
                        },
                    )
                logger.info(
                    "账号同步完成。 account_id=%s run_id=%s scanned=%s new=%s recovered=%s failed=%s",
                    account.id,
                    run.id,
                    stats.scanned_posts,
                    stats.new_posts,
                    stats.recovered_posts,
                    stats.failed_posts,
                )
        except Exception as exc:  # noqa: BLE001
            debug_context = await self._build_failure_debug_context()
            with session_factory() as session:
                account = session.get(Account, account_id)
                if account:
                    account.status = "failed"
                    account.last_error = str(exc)
                self._finalize_run(session, run.id, "failed", stats, str(exc))
                session.commit()
            if reporter is not None:
                await reporter.failed(
                    f"抓取失败：{exc}",
                    summary={
                        "scanned_posts": stats.scanned_posts,
                        "new_posts": stats.new_posts,
                        "recovered_posts": stats.recovered_posts,
                        "failed_posts": stats.failed_posts,
                    },
                    debug_context=debug_context,
                )
            logger.exception(
                "账号同步失败。 account_id=%s run_id=%s error=%s debug_context=%s",
                account_id,
                run.id,
                exc,
                debug_context,
            )

    async def _upsert_post(
        self,
        session: Session,
        account: Account,
        discovered: DiscoveredPost,
        stats: SyncStats,
        reporter: TaskProgressReporter | None = None,
        item_index: int | None = None,
        total_items: int | None = None,
    ) -> None:
        """根据发现结果同步单条帖子。"""

        existing = session.scalar(
            select(Post)
            .where(Post.shortcode == discovered.shortcode)
            .options(selectinload(Post.media_items))
        )
        is_new_post = existing is None
        logger.info(
            "开始同步单条帖子。 account_id=%s shortcode=%s is_new=%s",
            account.id,
            discovered.shortcode,
            is_new_post,
        )
        if reporter is not None and item_index is not None and total_items is not None:
            await reporter.item(
                "post",
                "running",
                f"开始处理帖子 {discovered.shortcode}。",
                shortcode=discovered.shortcode,
                current=item_index,
                total=total_items,
            )
            await reporter.progress(
                item_index - 1,
                total_items,
                "post",
                f"正在处理第 {item_index}/{total_items} 条帖子。",
                shortcode=discovered.shortcode,
            )

        if existing is None:
            existing = Post(
                account_id=account.id,
                shortcode=discovered.shortcode,
                url=discovered.url,
                published_at=discovered.published_at,
                post_type=discovered.post_type,
                crawl_status="pending",
            )
            session.add(existing)
            session.flush()
            stats.new_posts += 1
            logger.info("已创建新帖子记录。 account_id=%s shortcode=%s post_id=%s", account.id, discovered.shortcode, existing.id)

        existing.url = discovered.url
        existing.last_checked_at = datetime.now(timezone.utc)
        existing.published_at = discovered.published_at or existing.published_at
        existing.post_type = discovered.post_type or existing.post_type

        media_incomplete = any(
            item.upload_status != "uploaded" or not item.object_key or not self._storage.object_exists(item.object_key)
            for item in existing.media_items
        )
        stored_video_missing_audio = await self._post_contains_video_without_audio(existing.media_items)

        if not is_new_post and not needs_detail_refresh(existing) and not media_incomplete and not stored_video_missing_audio:
            existing.crawl_status = "completed"
            session.commit()
            if reporter is not None and item_index is not None and total_items is not None:
                await reporter.item(
                    "post",
                    "success",
                    f"帖子 {discovered.shortcode} 已完整，跳过重复抓取。",
                    shortcode=discovered.shortcode,
                )
                await reporter.progress(
                    item_index,
                    total_items,
                    "post",
                    f"帖子 {discovered.shortcode} 已完成。",
                    shortcode=discovered.shortcode,
                )
            logger.info("帖子数据已完整，跳过详情抓取。 account_id=%s shortcode=%s", account.id, discovered.shortcode)
            return

        detail = await self._crawler.fetch_post_detail(discovered.url, account.mode)
        existing.caption = detail.caption
        existing.like_count = detail.like_count
        existing.published_at = detail.published_at or existing.published_at
        existing.post_type = detail.post_type
        existing.media_count = len(detail.media_items)
        existing.last_error = None
        session.flush()

        try:
            synced_media_items = await self._sync_media_items(session, account, existing, detail)
            self._refresh_post_summary_fields(existing, detail, synced_media_items)
            existing.crawl_status = "completed"
            if not is_new_post:
                stats.recovered_posts += 1
            if reporter is not None and item_index is not None and total_items is not None:
                await reporter.item(
                    "post",
                    "success",
                    f"帖子 {discovered.shortcode} 抓取完成。",
                    shortcode=discovered.shortcode,
                    media_count=len(detail.media_items),
                )
                await reporter.progress(
                    item_index,
                    total_items,
                    "post",
                    f"帖子 {discovered.shortcode} 已完成。",
                    shortcode=discovered.shortcode,
                )
            logger.info("帖子同步成功。 account_id=%s shortcode=%s media_count=%s", account.id, discovered.shortcode, len(detail.media_items))
        except Exception as exc:  # noqa: BLE001
            existing.crawl_status = "failed"
            existing.last_error = str(exc)
            stats.failed_posts += 1
            if reporter is not None and item_index is not None and total_items is not None:
                await reporter.item(
                    "post",
                    "failed",
                    f"帖子 {discovered.shortcode} 抓取失败：{exc}",
                    shortcode=discovered.shortcode,
                )
                await reporter.progress(
                    item_index,
                    total_items,
                    "post",
                    f"帖子 {discovered.shortcode} 处理完成，但包含错误。",
                    shortcode=discovered.shortcode,
                )
            logger.exception(
                "帖子同步失败。 account_id=%s shortcode=%s error=%s debug_context=%s",
                account.id,
                discovered.shortcode,
                exc,
                await self._build_failure_debug_context(),
            )
        finally:
            session.commit()

    async def _sync_media_items(
        self,
        session: Session,
        account: Account,
        post: Post,
        detail: CrawledPost,
    ) -> list[MediaItem]:
        """同步帖子下的媒体项。"""

        existing_by_position = {item.position: item for item in post.media_items}
        expected_positions = {item.position for item in detail.media_items}
        synced_media_items: list[MediaItem] = []
        logger.info("开始同步媒体项。 post_id=%s shortcode=%s media_count=%s", post.id, post.shortcode, len(detail.media_items))

        for crawled_media in detail.media_items:
            media = existing_by_position.get(crawled_media.position)
            if media is None:
                media = MediaItem(
                    post=post,
                    position=crawled_media.position,
                    media_type=crawled_media.media_type,
                    source_url=crawled_media.source_url,
                )
                session.add(media)
                session.flush()
                logger.info("已创建媒体记录。 post_id=%s media_id=%s position=%s", post.id, media.id, crawled_media.position)

            media.media_type = crawled_media.media_type
            media.source_url = crawled_media.source_url
            media.preview_url = crawled_media.preview_url
            media.mime_type = crawled_media.mime_type or media.mime_type

            stored_video_missing_audio = await self._stored_video_object_lacks_audio(media)
            should_upload = (
                media.upload_status != "uploaded"
                or not media.object_key
                or not self._storage.object_exists(media.object_key)
                or stored_video_missing_audio
            )
            if not should_upload:
                synced_media_items.append(media)
                logger.info("媒体对象已存在，跳过上传。 post_id=%s media_id=%s object_key=%s", post.id, media.id, media.object_key)
                continue
            if stored_video_missing_audio:
                logger.info(
                    "已上传视频缺少音轨，准备重新下载修复。 post_id=%s media_id=%s object_key=%s",
                    post.id,
                    media.id,
                    media.object_key,
                )

            object_key, file_size, checksum = await self._download_and_upload(
                account.username,
                post.shortcode,
                post.url,
                crawled_media,
            )
            media.object_key = object_key
            media.file_size = file_size
            media.checksum_sha256 = checksum
            media.upload_status = "uploaded"
            media.uploaded_at = datetime.now(timezone.utc)
            media.last_error = None
            synced_media_items.append(media)
            logger.info(
                "媒体上传完成。 post_id=%s media_id=%s object_key=%s file_size=%s",
                post.id,
                media.id,
                object_key,
                file_size,
            )

        for stale_position, stale_media in existing_by_position.items():
            if stale_position in expected_positions:
                continue
            logger.info(
                "移除已不属于当前帖子详情的旧媒体记录。 post_id=%s media_id=%s position=%s source_url=%s",
                post.id,
                stale_media.id,
                stale_media.position,
                stale_media.source_url,
            )
            session.delete(stale_media)

        return sorted(synced_media_items, key=lambda item: item.position)

    def _refresh_post_summary_fields(self, post: Post, detail: CrawledPost, synced_media_items: list[MediaItem]) -> None:
        """把帖子级别常用摘要字段回写到 `posts` 表。"""

        current_media_items = sorted(
            [
                item
                for item in synced_media_items
                if item.upload_status == "uploaded" and item.object_key
            ],
            key=lambda item: item.position,
        )
        primary_stored_media = current_media_items[0] if current_media_items else None
        primary_detail_media = detail.media_items[0] if detail.media_items else None
        primary_video_media = next((item for item in detail.media_items if item.media_type == "video"), None)

        post.storage_url = (
            self._build_storage_access_url(post.id, primary_stored_media.id, primary_stored_media.object_key)
            if primary_stored_media
            else None
        )
        post.cover_url = (
            primary_video_media.preview_url
            if primary_video_media and primary_video_media.preview_url
            else primary_detail_media.preview_url
            if primary_detail_media and primary_detail_media.preview_url
            else primary_detail_media.source_url
            if primary_detail_media
            else None
        )
        post.video_url = primary_video_media.source_url if primary_video_media else None
        if detail.like_count is not None:
            post.like_count = detail.like_count

    def _build_storage_access_url(self, post_id: int, media_id: int, object_key: str | None = None) -> str:
        """构建媒体的绝对可访问地址。

        对公开桶，我们直接返回对象直链，让数据库里保存的就是最终可访问地址；
        对私有桶，则继续拼接应用域名上的代理路由，兼容旧的访问模式。
        """

        access_url = self._storage.build_access_url(post_id, media_id, object_key)
        if access_url.startswith(("http://", "https://")):
            return access_url
        return f"{self._settings.app_base_url.rstrip('/')}{access_url}"

    async def _post_contains_video_without_audio(self, media_items: list[MediaItem]) -> bool:
        """判断一组已落库媒体里是否存在需要因音轨问题重传的视频对象。

        当前同步策略已经调整为“优先保住视频本体可下载”，不再因为缺少音轨
        触发整条帖子的修复或重传。因此这里固定返回 `False`，避免旧视频被反复
        拉回下载流程，影响后续帖子继续同步。
        """

        _ = media_items
        return False

    async def _stored_video_object_lacks_audio(self, media: MediaItem) -> bool:
        """判断对象存储中的视频是否需要因缺少音轨而重传。

        为了避免“音轨缺失”持续打断同步，这里不再把无音轨视为异常状态。
        只要对象已经成功上传，我们就认为它满足当前“至少保存视频画面”的目标。
        """

        _ = media
        return False

    def _build_storage_probe_url(self, object_key: str) -> str:
        """构造供 `ffprobe` 校验对象内容的可访问地址。"""

        if self._storage.is_public_read_enabled():
            return self._storage.build_public_object_url(object_key)
        return self._storage.build_presigned_url(object_key, expires_seconds=600)

    async def _probe_media_streams(self, target: str) -> MediaProbeResult:
        """调用 `ffprobe` 读取媒体流摘要。

        Args:
            target: 本地文件路径或可直接访问的远程 URL。

        Returns:
            一个包含视频流、音频流和 codec 信息的摘要对象。

        Raises:
            RuntimeError: `ffprobe` 调用失败、超时或返回不可解析结果。
        """

        process = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name",
            "-of",
            "json",
            target,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        except TimeoutError as exc:
            process.kill()
            with suppress(ProcessLookupError):
                await process.communicate()
            raise RuntimeError(f"ffprobe 超时，无法分析媒体流。 target={target}") from exc

        if process.returncode != 0:
            raise RuntimeError(
                "ffprobe 执行失败。 "
                f"target={target} stderr={stderr.decode('utf-8', errors='ignore').strip() or '-'}"
            )

        return self._parse_media_probe_result(stdout.decode("utf-8", errors="ignore"))

    def _parse_media_probe_result(self, raw_output: str) -> MediaProbeResult:
        """把 `ffprobe` 的 JSON 输出转换成结构化摘要。"""

        try:
            payload = json.loads(raw_output or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("ffprobe 返回的结果不是合法 JSON。") from exc

        result = MediaProbeResult()
        for stream in payload.get("streams", []):
            if not isinstance(stream, dict):
                continue
            codec_type = str(stream.get("codec_type") or "").strip().lower()
            codec_name = str(stream.get("codec_name") or "").strip() or None
            if codec_type == "video":
                result.has_video = True
                result.video_codec = result.video_codec or codec_name
            elif codec_type == "audio":
                result.has_audio = True
                result.audio_codec = result.audio_codec or codec_name
        return result

    def _is_h264_codec(self, codec_name: str | None) -> bool:
        """判断视频 codec 是否已经属于 H.264 家族。

        macOS 原生播放器对 VP9、AV1、HEVC 等格式的可用性并不稳定。
        这里统一把 `h264/avc1/avc` 视为已兼容，其余格式都进入转码路径。
        """

        normalized = str(codec_name or "").strip().lower()
        return normalized in {"h264", "avc1", "avc"}

    def _create_temp_file_path(self, suffix: str = "") -> Path:
        """创建一个可手动清理的临时文件路径。"""

        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            return Path(temp_file.name)

    def _build_ffmpeg_header_lines(self, request_headers: dict[str, str]) -> str:
        """把浏览器态请求头转换成 `ffmpeg` 可接受的 HTTP 头字符串。

        `ffmpeg` 的 HTTP 协议支持通过 `-headers` 传入多行请求头。这里保留
        Referer、Origin、Cookie 等对 Instagram CDN 更关键的字段，让 DASH
        demuxer 在请求清单和分片时尽量复用浏览器上下文。
        """

        header_lines: list[str] = []
        for key in ("Referer", "Origin", "Accept", "Cookie", "X-CSRFToken"):
            value = str(request_headers.get(key) or "").strip()
            if value:
                header_lines.append(f"{key}: {value}")
        return "\r\n".join(header_lines)

    async def _download_via_dash_manifest(
        self,
        dash_manifest: str,
        output_path: Path,
        request_headers: dict[str, str],
        shortcode: str,
        position: int,
    ) -> None:
        """使用 `ffmpeg` 直接消费 DASH manifest 并输出带声视频。

        这么做是为了避免我们手工猜测“哪条 BaseURL 是完整视频、哪条是完整音轨”。
        对 Instagram 这类经常把视频拆成 DASH 分片流的站点，交给 `ffmpeg`
        的 DASH demuxer 处理通常更接近真实播放器行为，也更容易拿到完整音视频。
        """

        manifest_path = self._create_temp_file_path(suffix=".mpd")
        try:
            normalized_manifest = normalize_dash_manifest(dash_manifest)
            manifest_path.write_text(normalized_manifest, encoding="utf-8")
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-protocol_whitelist",
                "file,http,https,tcp,tls,crypto",
                "-allowed_extensions",
                "ALL",
                "-user_agent",
                request_headers.get("User-Agent") or DEFAULT_DOWNLOAD_USER_AGENT,
                "-headers",
                self._build_ffmpeg_header_lines(request_headers),
                "-i",
                str(manifest_path),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-preset",
                "medium",
                "-crf",
                "20",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                "-shortest",
                str(output_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=180)
            except TimeoutError as exc:
                process.kill()
                with suppress(ProcessLookupError):
                    await process.communicate()
                raise RuntimeError(
                    f"DASH manifest 下载超时。 shortcode={shortcode} position={position}"
                ) from exc

            if process.returncode != 0:
                raise RuntimeError(
                    "ffmpeg 基于 DASH manifest 取流失败。 "
                    f"shortcode={shortcode} position={position} stderr={stderr.decode('utf-8', errors='ignore').strip() or '-'}"
                )
        finally:
            with suppress(FileNotFoundError):
                manifest_path.unlink()

    async def _download_media_to_temp_file(
        self,
        client: httpx.AsyncClient,
        url: str,
        expected_media_type: str,
        shortcode: str,
        position: int,
        attempt: int,
    ) -> tuple[Path, str]:
        """把单个媒体 URL 下载到临时文件。

        该辅助方法把“下载直链”和“下载音轨”统一成一个入口，避免主流程里混入
        大段相似的流式写文件代码。
        """

        async with client.stream("GET", url, follow_redirects=True) as response:
            response.raise_for_status()
            response_content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            content_range = response.headers.get("content-range", "").strip()
            if expected_media_type == "video" and (response.status_code == 206 or content_range):
                raise RuntimeError(
                    "下载到的是视频分片而不是完整文件。 "
                    f"status={response.status_code} content_range={content_range or '-'}"
                )
            if expected_media_type == "video" and response_content_type and not response_content_type.startswith("video/"):
                logger.warning(
                    "视频媒体下载到的实际内容类型不是视频。 shortcode=%s position=%s source_url=%s content_type=%s",
                    shortcode,
                    position,
                    url,
                    response_content_type,
                )

            logger.info(
                "媒体下载成功，准备写入临时文件。 shortcode=%s position=%s status_code=%s attempt=%s media_type=%s",
                shortcode,
                position,
                response.status_code,
                attempt + 1,
                expected_media_type,
            )
            temp_path = self._create_temp_file_path(suffix=".mp4" if expected_media_type == "video" else "")
            with temp_path.open("wb") as file:
                async for chunk in response.aiter_bytes(chunk_size=1024 * 256):
                    if chunk:
                        file.write(chunk)
        return temp_path, response_content_type

    async def _merge_video_and_audio(
        self,
        video_path: Path,
        audio_path: Path,
        output_path: Path,
        shortcode: str,
        position: int,
    ) -> None:
        """使用 `ffmpeg` 把视频轨和音轨合成为最终 MP4。

        这里显式转成 H.264 + AAC，而不是继续 `copy` 原始视频轨。
        这样做的原因是 Instagram 下载到的很多视频实际是 VP9/AV1 单轨，
        浏览器通常能播，但 macOS 原生播放器兼容性较差。
        """

        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            "-shortest",
            str(output_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=120)
        except TimeoutError as exc:
            process.kill()
            with suppress(ProcessLookupError):
                await process.communicate()
            raise RuntimeError(
                f"ffmpeg 合并视频与音轨超时。 shortcode={shortcode} position={position}"
            ) from exc

        if process.returncode != 0:
            raise RuntimeError(
                "ffmpeg 合并视频与音轨失败。 "
                f"shortcode={shortcode} position={position} stderr={stderr.decode('utf-8', errors='ignore').strip() or '-'}"
            )

    async def _transcode_video_to_h264(
        self,
        input_path: Path,
        output_path: Path,
        shortcode: str,
        position: int,
    ) -> None:
        """把任意视频文件统一转成 H.264/AAC 的 `.mp4` 输出。

        该步骤专门用于修复“文件能在浏览器播放，但桌面播放器无法打开”的场景。
        即使输入已经带音轨，也会在这里统一收敛到更通用的编码组合。
        """

        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            str(input_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=180)
        except TimeoutError as exc:
            process.kill()
            with suppress(ProcessLookupError):
                await process.communicate()
            raise RuntimeError(f"ffmpeg H.264 转码超时。 shortcode={shortcode} position={position}") from exc

        if process.returncode != 0:
            raise RuntimeError(
                "ffmpeg H.264 转码失败。 "
                f"shortcode={shortcode} position={position} stderr={stderr.decode('utf-8', errors='ignore').strip() or '-'}"
            )

    async def _ensure_h264_video_file(
        self,
        input_path: Path,
        shortcode: str,
        position: int,
    ) -> Path:
        """确保最终待上传视频已经是 H.264。

        为了避免重复转码，这里先通过 `ffprobe` 识别 codec；
        只有当视频流不是 H.264 时，才额外生成一个转码后的临时文件。
        """

        probe_result = await self._probe_media_streams(str(input_path))
        if not probe_result.has_video:
            raise RuntimeError("待转码文件不包含视频流。")
        if self._is_h264_codec(probe_result.video_codec):
            return input_path

        output_path = self._create_temp_file_path(suffix=".mp4")
        await self._transcode_video_to_h264(
            input_path=input_path,
            output_path=output_path,
            shortcode=shortcode,
            position=position,
        )
        transcoded_probe = await self._probe_media_streams(str(output_path))
        if not self._is_h264_codec(transcoded_probe.video_codec):
            raise RuntimeError("视频转码后仍不是 H.264。")
        return output_path

    async def _download_and_upload(
        self,
        username: str,
        shortcode: str,
        referer_url: str,
        media: CrawledMedia,
    ) -> tuple[str, int, str]:
        """下载媒体到临时文件并上传到 MinIO。

        媒体原始文件通常来自 Instagram CDN。这里保持直连下载，
        但会复用当前浏览器里的登录态与请求头，尽量贴近真实浏览器访问路径，
        降低 Instagram 视频 CDN 对裸请求的拒绝概率。
        """

        media_type = getattr(media, "media_type", None)
        mime_type = getattr(media, "mime_type", None)
        audio_url = getattr(media, "audio_url", None)
        dash_manifest = getattr(media, "dash_manifest", None)
        request_headers = await self._build_media_request_headers(referer_url)
        timeout = httpx.Timeout(connect=min(self._settings.request_timeout, 30), read=180, write=30, pool=30)
        last_error: Exception | None = None

        logger.info(
            "开始下载媒体文件。 username=%s shortcode=%s position=%s source_url=%s has_audio_url=%s has_dash_manifest=%s",
            username,
            shortcode,
            media.position,
            media.source_url,
            bool(audio_url),
            bool(dash_manifest),
        )

        for attempt in range(3):
            temp_paths: list[Path] = []
            object_key = ""
            response_content_type = ""
            try:
                async with httpx.AsyncClient(
                    timeout=timeout,
                    trust_env=False,
                    headers=request_headers,
                ) as client:
                    download_path: Path | None = None
                    upload_path: Path
                    upload_content_type = response_content_type or mime_type

                    download_path, response_content_type = await self._download_media_to_temp_file(
                        client,
                        media.source_url,
                        expected_media_type=media_type or "image",
                        shortcode=shortcode,
                        position=media.position,
                        attempt=attempt,
                    )
                    temp_paths.append(download_path)
                    upload_path = download_path
                    upload_content_type = response_content_type or mime_type

                    if media_type == "video":
                        probe_result = await self._probe_media_streams(str(upload_path))
                        if not probe_result.has_video:
                            raise RuntimeError(
                                "下载到的资源不包含视频流，疑似误命中独立音轨。 "
                                f"shortcode={shortcode} position={media.position} content_type={upload_content_type or '-'} "
                                f"audio_codec={probe_result.audio_codec or '-'}"
                            )
                        if not probe_result.has_audio:
                            if audio_url and download_path is not None and upload_path == download_path:
                                audio_path, audio_content_type = await self._download_media_to_temp_file(
                                    client,
                                    audio_url,
                                    expected_media_type="audio",
                                    shortcode=shortcode,
                                    position=media.position,
                                    attempt=attempt,
                                )
                                temp_paths.append(audio_path)
                                merged_path = self._create_temp_file_path(suffix=".mp4")
                                temp_paths.append(merged_path)
                                await self._merge_video_and_audio(
                                    download_path,
                                    audio_path,
                                    merged_path,
                                    shortcode=shortcode,
                                    position=media.position,
                                )
                                merged_probe = await self._probe_media_streams(str(merged_path))
                                if not merged_probe.has_audio:
                                    raise RuntimeError("视频与音轨合并后仍未检测到音频流。")
                                upload_path = merged_path
                                upload_content_type = "video/mp4"
                                logger.info(
                                    "已为视频补齐独立音轨。 shortcode=%s position=%s audio_content_type=%s audio_codec=%s",
                                    shortcode,
                                    media.position,
                                    audio_content_type or "-",
                                    merged_probe.audio_codec or "-",
                                )
                            elif dash_manifest and download_path is not None and upload_path == download_path:
                                dash_output_path = self._create_temp_file_path(suffix=".mp4")
                                temp_paths.append(dash_output_path)
                                try:
                                    # 真实帖子实测表明：优先走“直链下载 + 独立音轨合流”更稳定，
                                    # 只有在抓取阶段仍未解析出 `audio_url` 时，才回退到让
                                    # `ffmpeg` 直接消费 MPD，尽量把 Homebrew ffmpeg/libxml2
                                    # 对部分 Instagram MPD 的兼容问题限制在最后兜底路径。
                                    await self._download_via_dash_manifest(
                                        dash_manifest=dash_manifest,
                                        output_path=dash_output_path,
                                        request_headers=request_headers,
                                        shortcode=shortcode,
                                        position=media.position,
                                    )
                                    dash_probe = await self._probe_media_streams(str(dash_output_path))
                                    if not dash_probe.has_video:
                                        raise RuntimeError("DASH manifest 输出结果不包含视频流。")
                                    if not dash_probe.has_audio:
                                        logger.warning(
                                            "DASH manifest 输出结果仍未包含音频流，将按无声视频继续保存。 "
                                            "shortcode=%s position=%s video_codec=%s",
                                            shortcode,
                                            media.position,
                                            dash_probe.video_codec or "-",
                                        )
                                    else:
                                        logger.info(
                                            "直链无音轨，已回退为 DASH manifest 直出。 shortcode=%s position=%s video_codec=%s audio_codec=%s",
                                            shortcode,
                                            media.position,
                                            dash_probe.video_codec or "-",
                                            dash_probe.audio_codec or "-",
                                        )
                                    upload_path = dash_output_path
                                    upload_content_type = "video/mp4"
                                except Exception as dash_exc:  # noqa: BLE001
                                    logger.warning(
                                        "直链无音轨且 DASH manifest 直出失败，将回退为无声视频继续保存。 "
                                        "shortcode=%s position=%s error=%s",
                                        shortcode,
                                        media.position,
                                        dash_exc,
                                    )
                                    # 某些 Instagram 帖子天然就是无声视频。此时只要已经拿到
                                    # 可播放的视频轨，就不应把“补音轨失败”升级为整次下载失败，
                                    # 否则会在重试 3 次后直接放弃保存该帖子。
                                    upload_path = download_path
                                    upload_content_type = response_content_type or mime_type
                            elif looks_like_instagram_dash_track(media.source_url):
                                logger.warning(
                                    "检测到 DASH 纯视频轨且未解析到音轨地址，将按无声视频继续保存。 "
                                    "shortcode=%s position=%s source_url=%s",
                                    shortcode,
                                    media.position,
                                    media.source_url,
                                )
                            else:
                                raise RuntimeError("视频下载结果未检测到音频流。")

                        h264_path = await self._ensure_h264_video_file(
                            input_path=upload_path,
                            shortcode=shortcode,
                            position=media.position,
                        )
                        if h264_path != upload_path:
                            temp_paths.append(h264_path)
                            upload_path = h264_path
                            upload_content_type = "video/mp4"
                            logger.info(
                                "视频已转码为 H.264。 shortcode=%s position=%s temp_path=%s",
                                shortcode,
                                media.position,
                                h264_path,
                            )

                    object_key = build_object_key(
                        username,
                        shortcode,
                        media.position,
                        media.source_url,
                        media_type=media_type,
                        content_type=upload_content_type,
                    )

                checksum = sha256_for_file(upload_path)
                file_size = upload_path.stat().st_size
                if media_type == "video" and file_size < 64 * 1024:
                    raise RuntimeError(f"视频文件过小，疑似分片或错误页。 file_size={file_size}")
                logger.info("临时文件已生成，准备上传到对象存储。 object_key=%s temp_path=%s", object_key, upload_path)
                self._storage.upload_file(object_key, upload_path, upload_content_type)
                return object_key, file_size, checksum
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                logger.warning(
                    "媒体下载失败，准备重试。 shortcode=%s position=%s attempt=%s error=%s",
                    shortcode,
                    media.position,
                    attempt + 1,
                    exc,
                )
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
            finally:
                for temp_path in reversed(temp_paths):
                    with suppress(FileNotFoundError):
                        os.unlink(temp_path)
                        logger.info("临时文件已清理。 temp_path=%s", temp_path)

        raise RuntimeError(f"媒体下载失败，已重试 3 次仍未成功: {last_error}")

    async def _build_media_request_headers(self, referer_url: str) -> dict[str, str]:
        """构建下载 Instagram 媒体时所需的浏览器态请求头。"""

        cookies = await self._browser_service.get_instagram_cookies()
        user_agent = await self._browser_service.get_user_agent()

        headers = {
            "User-Agent": user_agent or DEFAULT_DOWNLOAD_USER_AGENT,
            "Referer": referer_url,
            "Origin": "https://www.instagram.com",
            "Accept": "*/*",
        }
        if cookies:
            headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in cookies.items())
        if cookies.get("csrftoken"):
            headers["X-CSRFToken"] = cookies["csrftoken"]
        return headers

    def _finalize_run(self, session: Session, run_id: int, status: str, stats: SyncStats, error_summary: str | None) -> None:
        """更新运行记录的最终状态。"""

        run = session.get(CrawlRun, run_id)
        if not run:
            return
        run.status = status
        run.scanned_posts = stats.scanned_posts
        run.new_posts = stats.new_posts
        run.recovered_posts = stats.recovered_posts
        run.failed_posts = stats.failed_posts
        run.error_summary = error_summary
        run.ended_at = datetime.now(timezone.utc)
        logger.info(
            "运行记录已更新。 run_id=%s status=%s scanned=%s new=%s recovered=%s failed=%s",
            run_id,
            status,
            stats.scanned_posts,
            stats.new_posts,
            stats.recovered_posts,
            stats.failed_posts,
        )

    async def _build_failure_debug_context(self) -> dict[str, object]:
        """构造同步失败时写入日志的调试上下文。

        Returns:
            一份包含当前浏览器和 Instagram 登录态的字典，
            便于排查“浏览器已启动但未登录”或“浏览器根本没有拉起”等问题。
        """

        return {
            "crawler": await self._crawler.get_debug_snapshot(),
        }
