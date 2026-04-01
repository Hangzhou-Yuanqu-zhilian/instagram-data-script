"""账号数据导出服务。

该服务把数据库中的账号、帖子与媒体信息整理到本地目录，供用户在仓库
`data/exports/` 下直接查看和后续二次处理。
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import tempfile
import shutil
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import desc, select
from sqlalchemy.orm import selectinload

from app.db import get_session_factory
from app.models import Account, MediaItem, Post
from app.services.storage import ObjectStorage
from app.services.task_progress import TaskProgressReporter
from app.utils import guess_extension_from_url, sanitize_path_component

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ExportSummary:
    """描述一次账号导出的汇总结果。"""

    export_root: str
    post_count: int
    media_success_count: int
    media_failed_count: int


class AccountExporter:
    """负责把指定账号的完整数据导出到本地目录。"""

    def __init__(self, export_root: str = "data/exports", storage: ObjectStorage | None = None) -> None:
        self._export_root = Path(export_root)
        self._storage = storage or ObjectStorage()

    async def export_account(self, account_id: int, reporter: TaskProgressReporter | None = None) -> ExportSummary:
        """导出指定账号的账号信息、帖子信息和媒体文件。"""

        session_factory = get_session_factory()
        with session_factory() as session:
            account = session.scalar(
                select(Account)
                .where(Account.id == account_id)
                .options(selectinload(Account.posts).selectinload(Post.media_items))
            )
            if account is None:
                raise ValueError("账号不存在")

            posts = session.scalars(
                select(Post)
                .where(Post.account_id == account.id)
                .options(selectinload(Post.media_items))
                .order_by(desc(Post.published_at), desc(Post.created_at))
            ).all()

        export_dir = self._export_root / sanitize_path_component(account.username)
        if reporter:
            await reporter.stage("prepare", f"开始准备 @{account.username} 的导出目录。")
        await asyncio.to_thread(self._reset_export_dir, export_dir)

        if reporter:
            await reporter.progress(0, len(posts), "post", "已加载帖子列表，开始导出。")

        account_payload = self._build_account_payload(account, len(posts))
        await asyncio.to_thread(self._write_json, export_dir / "account.json", account_payload)

        media_success_count = 0
        media_failed_count = 0

        for index, post in enumerate(posts, start=1):
            post_dir = export_dir / "posts" / self._build_post_directory_name(post)
            media_dir = post_dir / "media"
            await asyncio.to_thread(media_dir.mkdir, parents=True, exist_ok=True)

            if reporter:
                await reporter.stage("export-post", f"正在导出帖子 {post.shortcode}。", shortcode=post.shortcode)
                await reporter.progress(index, len(posts), "post", f"正在处理第 {index}/{len(posts)} 条帖子。", shortcode=post.shortcode)

            await asyncio.to_thread(self._write_json, post_dir / "post.json", self._build_post_payload(post))
            await asyncio.to_thread(self._write_text, post_dir / "caption.txt", post.caption or "")

            media_reports: list[dict[str, Any]] = []
            total_media = len(post.media_items)
            for media_index, media in enumerate(post.media_items, start=1):
                if reporter:
                    await reporter.item(
                        "media",
                        "running",
                        f"正在导出媒体 {media_index}/{total_media or 1}。",
                        shortcode=post.shortcode,
                        media_id=media.id,
                        position=media.position,
                    )

                report = await self._export_media_item(media_dir, post, media)
                media_reports.append(report)
                if report["status"] == "success":
                    media_success_count += 1
                else:
                    media_failed_count += 1

                if reporter:
                    await reporter.item(
                        "media",
                        report["status"],
                        report["message"],
                        shortcode=post.shortcode,
                        media_id=media.id,
                        position=media.position,
                        file_name=report.get("file_name"),
                    )

            await asyncio.to_thread(self._write_json, post_dir / "export-report.json", {"media": media_reports})

        return ExportSummary(
            export_root=str(export_dir),
            post_count=len(posts),
            media_success_count=media_success_count,
            media_failed_count=media_failed_count,
        )

    def _reset_export_dir(self, export_dir: Path) -> None:
        """重建账号导出目录，确保本次导出与当前数据库快照一致。"""

        if export_dir.exists():
            shutil.rmtree(export_dir)
        export_dir.mkdir(parents=True, exist_ok=True)

    def _build_account_payload(self, account: Account, post_count: int) -> dict[str, Any]:
        """生成账号级导出元数据。"""

        return {
            "id": account.id,
            "username": account.username,
            "mode": account.mode,
            "status": account.status,
            "last_error": account.last_error,
            "last_crawled_at": account.last_crawled_at.isoformat() if account.last_crawled_at else None,
            "post_count": post_count,
            "exported_at": datetime.now(UTC).isoformat(),
        }

    def _build_post_payload(self, post: Post) -> dict[str, Any]:
        """生成帖子级导出元数据。"""

        return {
            "id": post.id,
            "shortcode": post.shortcode,
            "url": post.url,
            "caption": post.caption,
            "like_count": post.like_count,
            "storage_url": post.storage_url,
            "cover_url": post.cover_url,
            "video_url": post.video_url,
            "published_at": post.published_at.isoformat() if post.published_at else None,
            "created_at": post.created_at.isoformat() if post.created_at else None,
            "post_type": post.post_type,
            "media_count": post.media_count,
            "crawl_status": post.crawl_status,
            "last_error": post.last_error,
            "media_items": [
                {
                    "id": item.id,
                    "position": item.position,
                    "media_type": item.media_type,
                    "source_url": item.source_url,
                    "preview_url": item.preview_url,
                    "object_key": item.object_key,
                    "mime_type": item.mime_type,
                    "file_size": item.file_size,
                    "upload_status": item.upload_status,
                    "last_error": item.last_error,
                }
                for item in post.media_items
            ],
        }

    def _build_post_directory_name(self, post: Post) -> str:
        """为帖子生成稳定且可读的目录名。"""

        anchor = post.published_at or post.created_at or datetime.now(UTC)
        timestamp = anchor.astimezone(UTC).strftime("%Y%m%d_%H%M%S")
        return f"{timestamp}_{sanitize_path_component(post.shortcode)}"

    async def _export_media_item(self, media_dir: Path, post: Post, media: MediaItem) -> dict[str, Any]:
        """导出单个媒体文件，并返回结果摘要。"""

        extension = self._guess_media_extension(media)
        target_path = media_dir / f"{media.position:02d}{extension}"
        temp_paths: list[Path] = []
        source_label = "none"

        try:
            if media.object_key:
                try:
                    await asyncio.to_thread(self._storage.download_object_to_path, media.object_key, target_path)
                    source_label = "object_storage"
                except Exception as object_exc:  # noqa: BLE001
                    logger.warning(
                        "对象存储下载失败，准备回退源地址。 media_id=%s object_key=%s error=%s",
                        media.id,
                        media.object_key,
                        object_exc,
                    )
                    if not media.source_url:
                        raise

            if media.source_url and source_label == "none":
                await self._download_from_url(media.source_url, target_path)
                source_label = "source_url"

            if not target_path.exists():
                raise RuntimeError("媒体缺少可用的下载来源")

            if media.media_type == "video":
                normalized_path = await self._ensure_export_video_h264(target_path, post.shortcode, media.position)
                if normalized_path != target_path:
                    temp_paths.append(normalized_path)
                    normalized_target_path = media_dir / f"{media.position:02d}.mp4"
                    if normalized_target_path.exists() and normalized_target_path != target_path:
                        await asyncio.to_thread(normalized_target_path.unlink)
                    await asyncio.to_thread(normalized_path.replace, normalized_target_path)
                    if target_path != normalized_target_path:
                        with suppress(FileNotFoundError):
                            await asyncio.to_thread(target_path.unlink)
                    target_path = normalized_target_path

            return {
                "status": "success",
                "source": source_label,
                "message": f"媒体 {media.position} 已导出完成。",
                "file_name": target_path.name,
                "object_key": media.object_key,
                "source_url": media.source_url,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "导出媒体失败。 post_id=%s media_id=%s position=%s error=%s",
                post.id,
                media.id,
                media.position,
                exc,
            )
            return {
                "status": "failed",
                "source": "none",
                "message": f"媒体 {media.position} 导出失败：{exc}",
                "file_name": target_path.name,
                "error": str(exc),
            }
        finally:
            for temp_path in reversed(temp_paths):
                with suppress(FileNotFoundError):
                    os.unlink(temp_path)

    def _guess_media_extension(self, media: MediaItem) -> str:
        """根据对象键、源地址和 MIME 尽量推断导出文件后缀。"""

        if media.media_type == "video":
            return ".mp4"
        if media.object_key:
            suffix = Path(media.object_key).suffix
            if suffix:
                return suffix.lower()
        extension = guess_extension_from_url(media.source_url or "", fallback="")
        if extension:
            return extension.lower()
        mime_type = (media.mime_type or "").split(";", 1)[0].strip()
        guessed = mimetypes.guess_extension(mime_type) if mime_type else None
        if guessed:
            return guessed
        return ".mp4" if media.media_type == "video" else ".jpg"

    async def _download_from_url(self, source_url: str, target_path: Path) -> None:
        """从远端 URL 下载媒体文件到本地。"""

        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            response = await client.get(source_url)
            response.raise_for_status()
            await asyncio.to_thread(target_path.write_bytes, response.content)

    def _create_temp_file_path(self, suffix: str = "") -> Path:
        """创建一个供导出转码流程使用的临时文件路径。"""

        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            return Path(temp_file.name)

    async def _probe_media_streams(self, target: str) -> tuple[bool, str | None]:
        """读取导出后视频是否包含视频流以及当前 codec。"""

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
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            raise RuntimeError(
                "ffprobe 执行失败。 "
                f"target={target} stderr={stderr.decode('utf-8', errors='ignore').strip() or '-'}"
            )

        payload = json.loads(stdout.decode("utf-8", errors="ignore") or "{}")
        for stream in payload.get("streams", []):
            if str(stream.get("codec_type") or "").strip().lower() == "video":
                return True, str(stream.get("codec_name") or "").strip() or None
        return False, None

    def _is_h264_codec(self, codec_name: str | None) -> bool:
        """判断一个视频 codec 是否已经属于 H.264 家族。"""

        normalized = str(codec_name or "").strip().lower()
        return normalized in {"h264", "avc1", "avc"}

    async def _transcode_video_to_h264(self, input_path: Path, output_path: Path, shortcode: str, position: int) -> None:
        """把导出目录中的视频统一转成 H.264/AAC。"""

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
        _stdout, stderr = await process.communicate()
        if process.returncode != 0:
            raise RuntimeError(
                "ffmpeg H.264 转码失败。 "
                f"shortcode={shortcode} position={position} stderr={stderr.decode('utf-8', errors='ignore').strip() or '-'}"
            )

    async def _ensure_export_video_h264(self, input_path: Path, shortcode: str, position: int) -> Path:
        """确保导出目录中的视频最终是 H.264 编码。"""

        has_video, codec_name = await self._probe_media_streams(str(input_path))
        if not has_video:
            raise RuntimeError("导出视频不包含视频流。")
        if self._is_h264_codec(codec_name):
            return input_path

        output_path = self._create_temp_file_path(suffix=".mp4")
        await self._transcode_video_to_h264(input_path, output_path, shortcode, position)
        has_video_after, codec_after = await self._probe_media_streams(str(output_path))
        if not has_video_after or not self._is_h264_codec(codec_after):
            raise RuntimeError("导出视频转码后仍不是 H.264。")
        return output_path

    def _write_json(self, path: Path, payload: dict[str, Any]) -> None:
        """把 JSON 数据落盘到指定路径。"""

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    def _write_text(self, path: Path, content: str) -> None:
        """把文本内容写入文件。"""

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
