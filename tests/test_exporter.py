"""账号导出服务测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.services.exporter as exporter_module
from app.db import Base
from app.models import Account, MediaItem, Post
from app.services.exporter import AccountExporter
from app.services.task_progress import TaskProgressBus, TaskProgressReporter


def test_export_account_writes_expected_directory_tree(monkeypatch, tmp_path: Path) -> None:
    """导出服务应按用户名和帖子目录输出元数据与媒体文件。"""

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)

    with session_factory() as session:
        account = Account(username="demo_user", mode="session", status="idle")
        session.add(account)
        session.flush()

        post = Post(
            account_id=account.id,
            shortcode="ABC123",
            url="https://www.instagram.com/p/ABC123/",
            caption="示例正文",
            post_type="image",
            media_count=1,
            crawl_status="completed",
        )
        session.add(post)
        session.flush()

        session.add(
            MediaItem(
                post_id=post.id,
                position=0,
                media_type="image",
                source_url="https://cdn.example.com/fallback.jpg",
                object_key="instagram/demo_user/ABC123/00.jpg",
                upload_status="uploaded",
                mime_type="image/jpeg",
            )
        )
        session.commit()
        account_id = account.id

    monkeypatch.setattr(exporter_module, "get_session_factory", lambda: session_factory)
    storage = SimpleNamespace(download_object_to_path=lambda _key, target: Path(target).write_bytes(b"from-object-storage"))
    exporter = AccountExporter(export_root=str(tmp_path / "exports"), storage=storage)
    reporter_bus = TaskProgressBus()
    reporter_task = asyncio.run(reporter_bus.create_task("export", account_id, "导出 @demo_user"))
    reporter = TaskProgressReporter(reporter_bus, reporter_task.task_id)

    summary = asyncio.run(exporter.export_account(account_id, reporter))

    export_root = tmp_path / "exports" / "demo_user"
    post_dirs = list((export_root / "posts").iterdir())
    assert summary.export_root == str(export_root)
    assert summary.post_count == 1
    assert summary.media_success_count == 1
    assert summary.media_failed_count == 0
    assert (export_root / "account.json").exists()
    assert len(post_dirs) == 1
    assert json.loads((post_dirs[0] / "post.json").read_text(encoding="utf-8"))["shortcode"] == "ABC123"
    assert (post_dirs[0] / "caption.txt").read_text(encoding="utf-8") == "示例正文"
    assert (post_dirs[0] / "media" / "00.jpg").read_bytes() == b"from-object-storage"


def test_export_account_falls_back_to_source_url_when_object_download_fails(monkeypatch, tmp_path: Path) -> None:
    """对象存储下载失败时，应回退到源地址下载媒体。"""

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)

    with session_factory() as session:
        account = Account(username="fallback_user", mode="session", status="idle")
        session.add(account)
        session.flush()

        post = Post(account_id=account.id, shortcode="XYZ999", url="https://example.com/p/XYZ999/", post_type="video")
        session.add(post)
        session.flush()

        session.add(
            MediaItem(
                post_id=post.id,
                position=0,
                media_type="video",
                source_url="https://cdn.example.com/video.mp4",
                object_key="instagram/fallback_user/XYZ999/00.mp4",
                upload_status="uploaded",
                mime_type="video/mp4",
            )
        )
        session.commit()
        account_id = account.id

    monkeypatch.setattr(exporter_module, "get_session_factory", lambda: session_factory)

    def fail_download(_key: str, _target: Path) -> None:
        """模拟对象存储不可用。"""

        raise RuntimeError("object missing")

    exporter = AccountExporter(export_root=str(tmp_path / "exports"), storage=SimpleNamespace(download_object_to_path=fail_download))

    async def fake_download_from_url(_source_url: str, target_path: Path) -> None:
        """模拟源地址下载成功。"""

        target_path.write_bytes(b"from-source-url")

    exporter._download_from_url = fake_download_from_url  # type: ignore[method-assign]
    exporter._ensure_export_video_h264 = lambda input_path, shortcode, position: asyncio.sleep(0, result=input_path)  # type: ignore[method-assign]

    summary = asyncio.run(exporter.export_account(account_id))

    exported_media = next((tmp_path / "exports" / "fallback_user" / "posts").iterdir()) / "media" / "00.mp4"
    assert summary.media_success_count == 1
    assert summary.media_failed_count == 0
    assert exported_media.read_bytes() == b"from-source-url"


def test_export_account_transcodes_non_h264_video_to_mp4(monkeypatch, tmp_path: Path) -> None:
    """导出视频若不是 H.264，应在导出目录中转成 `.mp4`。"""

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)

    with session_factory() as session:
        account = Account(username="video_user", mode="session", status="idle")
        session.add(account)
        session.flush()

        post = Post(account_id=account.id, shortcode="VID001", url="https://example.com/p/VID001/", post_type="video")
        session.add(post)
        session.flush()

        session.add(
            MediaItem(
                post_id=post.id,
                position=0,
                media_type="video",
                source_url="https://cdn.example.com/video.webm",
                object_key="instagram/video_user/VID001/00.webm",
                upload_status="uploaded",
                mime_type="video/webm",
            )
        )
        session.commit()
        account_id = account.id

    monkeypatch.setattr(exporter_module, "get_session_factory", lambda: session_factory)
    storage = SimpleNamespace(download_object_to_path=lambda _key, target: Path(target).write_bytes(b"vp9-video"))
    exporter = AccountExporter(export_root=str(tmp_path / "exports"), storage=storage)

    async def fake_probe_media_streams(target: str) -> tuple[bool, str | None]:
        """首次探测为 VP9，转码后为 H.264。"""

        if target.endswith("export-h264.mp4"):
            return True, "h264"
        return True, "vp9"

    async def fake_transcode_video_to_h264(input_path: Path, output_path: Path, shortcode: str, position: int) -> None:
        """模拟导出阶段转码成功。"""

        assert input_path.read_bytes() == b"vp9-video"
        assert shortcode == "VID001"
        assert position == 0
        output_path.write_bytes(b"h264-export-video")

    exporter._probe_media_streams = fake_probe_media_streams  # type: ignore[method-assign]
    exporter._transcode_video_to_h264 = fake_transcode_video_to_h264  # type: ignore[method-assign]
    exporter._create_temp_file_path = lambda suffix="": tmp_path / f"export-h264{suffix}"  # type: ignore[method-assign]

    summary = asyncio.run(exporter.export_account(account_id))

    exported_media = next((tmp_path / "exports" / "video_user" / "posts").iterdir()) / "media" / "00.mp4"
    assert summary.media_success_count == 1
    assert summary.media_failed_count == 0
    assert exported_media.read_bytes() == b"h264-export-video"
