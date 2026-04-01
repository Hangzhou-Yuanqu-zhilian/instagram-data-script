"""同步逻辑的纯函数测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.db import Base
from app.domain import CrawledMedia, CrawledPost
from app.models import Account, CrawlRun, MediaItem, Post
from app.services.sync import MediaProbeResult, SyncManager, build_object_key, needs_detail_refresh


def test_build_object_key_uses_username_shortcode_and_position() -> None:
    """对象键应该稳定地包含账号、帖子和媒体顺序。"""

    object_key = build_object_key("demo_user", "ABC123", 2, "https://cdn.example.com/photo.jpg")
    assert object_key == "instagram/demo_user/ABC123/02.jpg"


def test_build_object_key_forces_mp4_extension_for_video() -> None:
    """视频对象键应统一收敛为 `.mp4`，避免对象名残留 WebM 等不兼容后缀。"""

    object_key = build_object_key(
        "demo_user",
        "ABC123",
        0,
        "https://cdn.example.com/video.webm",
        media_type="video",
        content_type="video/webm",
    )
    assert object_key == "instagram/demo_user/ABC123/00.mp4"


def test_needs_detail_refresh_when_caption_missing() -> None:
    """缺少正文时应重新抓取详情。"""

    post = Post(shortcode="A", account_id=1, url="https://example.com/p/A", caption=None, media_count=1, crawl_status="completed")
    post.media_items = [MediaItem(position=0, media_type="image", source_url="https://example.com/a.jpg", upload_status="uploaded")]
    assert needs_detail_refresh(post) is True


def test_needs_detail_refresh_when_media_complete() -> None:
    """当正文和媒体都完整时，不应重复抓取。"""

    post = Post(shortcode="A", account_id=1, url="https://example.com/p/A", caption="ok", media_count=1, crawl_status="completed", storage_url="http://127.0.0.1:8080/media/1/1")
    post.media_items = [MediaItem(position=0, media_type="image", source_url="https://example.com/a.jpg", upload_status="uploaded", object_key="foo")]
    assert needs_detail_refresh(post) is False


def test_needs_detail_refresh_when_video_is_actually_cover_image() -> None:
    """历史上误把视频抓成封面图时，应允许后续同步自动修复。"""

    post = Post(shortcode="A", account_id=1, url="https://example.com/p/A", caption="ok", media_count=1, crawl_status="completed", storage_url="http://127.0.0.1:8080/media/1/1")
    post.media_items = [
        MediaItem(
            position=0,
            media_type="video",
            source_url="https://example.com/cover.jpg",
            upload_status="uploaded",
            object_key="instagram/demo/A/00.jpg",
            mime_type="image/jpeg",
        )
    ]
    assert needs_detail_refresh(post) is True


def test_needs_detail_refresh_when_video_post_contains_extra_image_item() -> None:
    """纯视频帖子若夹带旧的图片媒体记录，应重新抓取并清理。"""

    post = Post(shortcode="A", account_id=1, url="https://example.com/p/A", caption="ok", media_count=2, crawl_status="completed", post_type="video", storage_url="http://127.0.0.1:8080/media/1/1", cover_url="https://example.com/poster.jpg", video_url="https://example.com/video.mp4")
    post.media_items = [
        MediaItem(position=0, media_type="video", source_url="https://example.com/video.mp4", upload_status="uploaded", object_key="instagram/demo/A/00.mp4", mime_type="video/mp4"),
        MediaItem(position=1, media_type="image", source_url="https://example.com/avatar.jpg", upload_status="uploaded", object_key="instagram/demo/A/01.jpg", mime_type="image/jpeg"),
    ]
    assert needs_detail_refresh(post) is True


def test_needs_detail_refresh_when_video_url_is_partial_range() -> None:
    """若视频源地址还是分片 URL，应强制重新抓取。"""

    post = Post(shortcode="A", account_id=1, url="https://example.com/p/A", caption="ok", media_count=1, crawl_status="completed", post_type="video", storage_url="http://127.0.0.1:8080/media/1/1", cover_url="https://example.com/poster.jpg", video_url="https://example.com/video.mp4")
    post.media_items = [
        MediaItem(
            position=0,
            media_type="video",
            source_url="https://example.com/video.mp4?bytestart=0&byteend=817",
            upload_status="uploaded",
            object_key="instagram/demo/A/00.mp4",
            mime_type="video/mp4",
            file_size=818,
        )
    ]
    assert needs_detail_refresh(post) is True


def test_needs_detail_refresh_when_storage_url_missing() -> None:
    """旧帖子如果还没有帖子级别的可访问地址，应重新抓取补齐摘要字段。"""

    post = Post(shortcode="A", account_id=1, url="https://example.com/p/A", caption="ok", media_count=1, crawl_status="completed")
    post.media_items = [MediaItem(position=0, media_type="image", source_url="https://example.com/a.jpg", upload_status="uploaded", object_key="foo")]
    assert needs_detail_refresh(post) is True


def test_download_and_upload_uses_browser_headers_and_direct_httpx_client(monkeypatch, tmp_path: Path) -> None:
    """媒体下载应复用浏览器登录态，并显式关闭环境变量代理干扰。"""

    captured: dict[str, object] = {}

    class FakeResponse:
        """模拟 `httpx` 流式响应对象。"""

        headers = {"content-type": "image/jpeg"}
        status_code = 200

        def raise_for_status(self) -> None:
            """模拟成功状态。"""

        async def aiter_bytes(self, chunk_size: int = 0):
            """返回固定内容，模拟流式下载。"""

            _ = chunk_size
            yield b"demo-bytes"

    class FakeStreamContext:
        """模拟 `client.stream()` 返回的异步上下文管理器。"""

        async def __aenter__(self) -> FakeResponse:
            return FakeResponse()

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

    class FakeAsyncClient:
        """记录 `httpx.AsyncClient` 的初始化参数，并返回假流式响应。"""

        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        async def __aenter__(self) -> FakeAsyncClient:
            """进入异步上下文管理器。"""

            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            """退出异步上下文管理器。"""

        def stream(self, method: str, url: str, follow_redirects: bool) -> FakeStreamContext:
            """记录请求参数，并返回假流式上下文。"""

            captured["method"] = method
            captured["url"] = url
            captured["follow_redirects"] = follow_redirects
            return FakeStreamContext()

    monkeypatch.setattr("app.services.sync.httpx.AsyncClient", FakeAsyncClient)

    manager = SyncManager()
    manager._storage = SimpleNamespace(upload_file=lambda *_args, **_kwargs: None)  # type: ignore[assignment]
    manager._browser_service = SimpleNamespace(  # type: ignore[assignment]
        get_instagram_cookies=lambda: asyncio.sleep(0, result={"sessionid": "abc", "csrftoken": "csrf"}),
        get_user_agent=lambda: asyncio.sleep(0, result="Mozilla/Test"),
    )

    media = SimpleNamespace(
        position=1,
        source_url="https://cdn.example.com/photo.jpg",
        mime_type="image/jpeg",
    )

    object_key, file_size, checksum = asyncio.run(
        manager._download_and_upload("demo", "ABC123", "https://www.instagram.com/p/ABC123/", media)  # type: ignore[arg-type]
    )

    assert object_key == "instagram/demo/ABC123/01.jpg"
    assert file_size == len(b"demo-bytes")
    assert checksum
    assert captured["trust_env"] is False
    assert captured["headers"] == {
        "User-Agent": "Mozilla/Test",
        "Referer": "https://www.instagram.com/p/ABC123/",
        "Origin": "https://www.instagram.com",
        "Accept": "*/*",
        "Cookie": "sessionid=abc; csrftoken=csrf",
        "X-CSRFToken": "csrf",
    }


def test_download_and_upload_merges_audio_track_when_video_source_is_silent(monkeypatch, tmp_path: Path) -> None:
    """视频源若只有画面轨道，应下载独立音轨并在上传前合成为完整 MP4。"""

    class FakeAsyncClient:
        """提供最小异步上下文能力，避免真实发起 HTTP 请求。"""

        def __init__(self, **_kwargs: object) -> None:
            """记录初始化参数的需求已由其它测试覆盖，这里无需额外处理。"""

        async def __aenter__(self) -> FakeAsyncClient:
            """进入异步上下文管理器。"""

            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            """退出异步上下文管理器。"""

    monkeypatch.setattr("app.services.sync.httpx.AsyncClient", FakeAsyncClient)

    manager = SyncManager()
    uploaded: dict[str, object] = {}
    created_paths: list[Path] = []

    def fake_upload_file(object_key: str, local_path: Path, content_type: str | None = None) -> None:
        """记录最终被上传的文件。"""

        uploaded["object_key"] = object_key
        uploaded["content_type"] = content_type
        uploaded["payload"] = local_path.read_bytes()

    manager._storage = SimpleNamespace(upload_file=fake_upload_file)  # type: ignore[assignment]
    manager._browser_service = SimpleNamespace(  # type: ignore[assignment]
        get_instagram_cookies=lambda: asyncio.sleep(0, result={"sessionid": "abc", "csrftoken": "csrf"}),
        get_user_agent=lambda: asyncio.sleep(0, result="Mozilla/Test"),
    )

    async def fake_download_media_to_temp_file(
        _client: object,
        url: str,
        expected_media_type: str,
        shortcode: str,
        position: int,
        attempt: int,
    ) -> tuple[Path, str]:
        """根据下载类型返回事先写好的临时文件。"""

        _ = (_client, shortcode, position, attempt)
        suffix = ".mp4" if expected_media_type == "video" else ".m4a"
        path = tmp_path / f"{expected_media_type}-{len(created_paths)}{suffix}"
        if expected_media_type == "video":
            path.write_bytes(b"video-track-only")
            created_paths.append(path)
            return path, "video/mp4"
        assert url == "https://cdn.example.com/audio-track.m4a"
        path.write_bytes(b"audio-track")
        created_paths.append(path)
        return path, "audio/mp4"

    async def fake_probe_media_streams(target: str) -> MediaProbeResult:
        """第一次探测判定原视频无声，第二次探测判定合成文件已是 H.264 带音轨。"""

        if target.endswith("merged-output.mp4"):
            return MediaProbeResult(has_video=True, has_audio=True, video_codec="h264", audio_codec="aac")
        return MediaProbeResult(has_video=True, has_audio=False, video_codec="vp9", audio_codec=None)

    async def fake_merge_video_and_audio(
        video_path: Path,
        audio_path: Path,
        output_path: Path,
        shortcode: str,
        position: int,
    ) -> None:
        """模拟 ffmpeg 合并结果，并验证输入路径来自前两步下载。"""

        assert video_path.read_bytes() == b"video-track-only"
        assert audio_path.read_bytes() == b"audio-track"
        assert shortcode == "ABC123"
        assert position == 0
        output_path.write_bytes(b"merged-video-with-audio" * 4096)

    def fake_create_temp_file_path(suffix: str = "") -> Path:
        """为合成输出提供稳定文件名，方便测试探测分支。"""

        path = tmp_path / f"merged-output{suffix}"
        created_paths.append(path)
        return path

    manager._download_media_to_temp_file = fake_download_media_to_temp_file  # type: ignore[method-assign]
    manager._probe_media_streams = fake_probe_media_streams  # type: ignore[method-assign]
    manager._merge_video_and_audio = fake_merge_video_and_audio  # type: ignore[method-assign]
    manager._create_temp_file_path = fake_create_temp_file_path  # type: ignore[method-assign]

    media = SimpleNamespace(
        position=0,
        media_type="video",
        source_url="https://cdn.example.com/video-track.mp4?bytestart=0&byteend=999",
        audio_url="https://cdn.example.com/audio-track.m4a",
        mime_type="video/mp4",
    )

    object_key, file_size, checksum = asyncio.run(
        manager._download_and_upload("demo", "ABC123", "https://www.instagram.com/p/ABC123/", media)  # type: ignore[arg-type]
    )

    assert object_key == "instagram/demo/ABC123/00.mp4"
    assert file_size == len(b"merged-video-with-audio" * 4096)
    assert checksum
    assert uploaded["content_type"] == "video/mp4"
    assert uploaded["payload"] == b"merged-video-with-audio" * 4096


def test_download_and_upload_prefers_direct_merge_when_audio_url_is_available(monkeypatch, tmp_path: Path) -> None:
    """若已能直接拿到音轨地址，应优先走直链下载和合流，而不是先读 MPD。"""

    class FakeAsyncClient:
        """提供最小异步上下文能力，避免真实发起 HTTP 请求。"""

        def __init__(self, **_kwargs: object) -> None:
            """当前测试不需要记录初始化参数。"""

        async def __aenter__(self) -> FakeAsyncClient:
            """进入异步上下文管理器。"""

            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            """退出异步上下文管理器。"""

    monkeypatch.setattr("app.services.sync.httpx.AsyncClient", FakeAsyncClient)

    manager = SyncManager()
    uploaded: dict[str, object] = {}

    def fake_upload_file(object_key: str, local_path: Path, content_type: str | None = None) -> None:
        """记录最终被上传的文件。"""

        uploaded["object_key"] = object_key
        uploaded["content_type"] = content_type
        uploaded["payload"] = local_path.read_bytes()

    manager._storage = SimpleNamespace(upload_file=fake_upload_file)  # type: ignore[assignment]
    manager._browser_service = SimpleNamespace(  # type: ignore[assignment]
        get_instagram_cookies=lambda: asyncio.sleep(0, result={"sessionid": "abc", "csrftoken": "csrf"}),
        get_user_agent=lambda: asyncio.sleep(0, result="Mozilla/Test"),
    )

    created_paths: list[Path] = []

    async def fake_download_via_dash_manifest(*_args: object, **_kwargs: object) -> None:
        """已拿到音轨时，不应再先尝试 MPD 直出。"""

        raise AssertionError("不应优先调用 DASH manifest 直出")

    async def fake_download_media_to_temp_file(
        _client: object,
        url: str,
        expected_media_type: str,
        shortcode: str,
        position: int,
        attempt: int,
    ) -> tuple[Path, str]:
        """视频直链返回无声音轨文件，音频直链返回独立音轨。"""

        _ = (_client, shortcode, position, attempt)
        suffix = ".mp4" if expected_media_type == "video" else ".m4a"
        path = tmp_path / f"{expected_media_type}-{len(created_paths)}{suffix}"
        if expected_media_type == "video":
            path.write_bytes(b"dash-video-track-only")
            created_paths.append(path)
            return path, "video/mp4"
        assert url == "https://cdn.example.com/audio-track.m4a"
        path.write_bytes(b"dash-audio-track")
        created_paths.append(path)
        return path, "audio/mp4"

    async def fake_merge_video_and_audio(
        video_path: Path,
        audio_path: Path,
        output_path: Path,
        shortcode: str,
        position: int,
    ) -> None:
        """模拟合流后得到带声视频。"""

        assert shortcode == "ABC123"
        assert position == 0
        assert video_path.read_bytes() == b"dash-video-track-only"
        assert audio_path.read_bytes() == b"dash-audio-track"
        output_path.write_bytes(b"dash-merged-video-with-audio" * 4096)

    async def fake_probe_media_streams(target: str) -> MediaProbeResult:
        """首次探测判定直链视频无声，合流结果判定已是 H.264 带音轨。"""

        if target.endswith("video-0.mp4"):
            return MediaProbeResult(has_video=True, has_audio=False, video_codec="vp9", audio_codec=None)
        if target.endswith(".mp4"):
            return MediaProbeResult(has_video=True, has_audio=True, video_codec="h264", audio_codec="aac")
        if target.endswith(".m4a"):
            return MediaProbeResult(has_video=False, has_audio=True, video_codec=None, audio_codec="aac")
        raise AssertionError(f"unexpected probe target: {target}")

    manager._download_via_dash_manifest = fake_download_via_dash_manifest  # type: ignore[method-assign]
    manager._download_media_to_temp_file = fake_download_media_to_temp_file  # type: ignore[method-assign]
    manager._merge_video_and_audio = fake_merge_video_and_audio  # type: ignore[method-assign]
    manager._probe_media_streams = fake_probe_media_streams  # type: ignore[method-assign]

    media = SimpleNamespace(
        position=0,
        media_type="video",
        source_url="https://cdn.example.com/video-track.mp4?bytestart=0&byteend=999",
        audio_url="https://cdn.example.com/audio-track.m4a",
        dash_manifest="<MPD><Period></Period></MPD>",
        mime_type="video/mp4",
    )

    object_key, file_size, checksum = asyncio.run(
        manager._download_and_upload("demo", "ABC123", "https://www.instagram.com/p/ABC123/", media)  # type: ignore[arg-type]
    )

    assert object_key == "instagram/demo/ABC123/00.mp4"
    assert file_size == len(b"dash-merged-video-with-audio" * 4096)
    assert checksum
    assert uploaded["content_type"] == "video/mp4"
    assert uploaded["payload"] == b"dash-merged-video-with-audio" * 4096


def test_download_and_upload_keeps_silent_dash_video_when_audio_cannot_be_resolved(monkeypatch, tmp_path: Path) -> None:
    """DASH 纯视频轨若最终仍拿不到音轨，也应保留无声视频而不是整次判失败。"""

    class FakeAsyncClient:
        """提供最小异步上下文能力，避免真实发起 HTTP 请求。"""

        def __init__(self, **_kwargs: object) -> None:
            """当前测试不需要记录初始化参数。"""

        async def __aenter__(self) -> FakeAsyncClient:
            """进入异步上下文管理器。"""

            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            """退出异步上下文管理器。"""

    monkeypatch.setattr("app.services.sync.httpx.AsyncClient", FakeAsyncClient)

    manager = SyncManager()
    uploaded: dict[str, object] = {}

    def fake_upload_file(object_key: str, local_path: Path, content_type: str | None = None) -> None:
        """记录最终上传的无声视频文件。"""

        uploaded["object_key"] = object_key
        uploaded["content_type"] = content_type
        uploaded["payload"] = local_path.read_bytes()

    manager._storage = SimpleNamespace(upload_file=fake_upload_file)  # type: ignore[assignment]
    manager._browser_service = SimpleNamespace(  # type: ignore[assignment]
        get_instagram_cookies=lambda: asyncio.sleep(0, result={"sessionid": "abc", "csrftoken": "csrf"}),
        get_user_agent=lambda: asyncio.sleep(0, result="Mozilla/Test"),
    )

    async def fake_download_media_to_temp_file(
        _client: object,
        _url: str,
        expected_media_type: str,
        shortcode: str,
        position: int,
        attempt: int,
    ) -> tuple[Path, str]:
        """返回一个只有视频流的 DASH 文件。"""

        _ = (_client, shortcode, position, attempt)
        assert expected_media_type == "video"
        path = tmp_path / "silent-dash.mp4"
        path.write_bytes(b"silent-dash-video" * 4096)
        return path, "video/mp4"

    async def fake_probe_media_streams(target: str) -> MediaProbeResult:
        """无论探测原始文件还是转码后文件，都保持“有视频、无音频”的结论。"""

        _ = target
        return MediaProbeResult(has_video=True, has_audio=False, video_codec="h264", audio_codec=None)

    manager._download_media_to_temp_file = fake_download_media_to_temp_file  # type: ignore[method-assign]
    manager._probe_media_streams = fake_probe_media_streams  # type: ignore[method-assign]

    media = SimpleNamespace(
        position=0,
        media_type="video",
        source_url="https://video.cdn.example.com/v/t50.2886-16/12345678_987654321_n.mp4?bytestart=0&byteend=999",
        audio_url=None,
        dash_manifest=None,
        mime_type="video/mp4",
    )

    object_key, file_size, checksum = asyncio.run(
        manager._download_and_upload("demo", "ABC123", "https://www.instagram.com/p/ABC123/", media)  # type: ignore[arg-type]
    )

    assert object_key == "instagram/demo/ABC123/00.mp4"
    assert file_size == len(b"silent-dash-video" * 4096)
    assert checksum
    assert uploaded["content_type"] == "video/mp4"
    assert uploaded["payload"] == b"silent-dash-video" * 4096


def test_download_via_dash_manifest_normalizes_xml_and_allows_mpd_extension(monkeypatch, tmp_path: Path) -> None:
    """`ffmpeg` 直读 MPD 前应先修正裸 `&`，并显式放开 `.mpd` 输入扩展名。"""

    manager = SyncManager()
    captured: dict[str, object] = {}

    class FakeProcess:
        """模拟成功退出的 `ffmpeg` 子进程。"""

        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            """返回空的标准输出和标准错误。"""

            return b"", b""

    async def fake_create_subprocess_exec(*args: object, **kwargs: object) -> FakeProcess:
        """记录 `ffmpeg` 的参数与写盘后的 MPD 内容。"""

        captured["args"] = args
        captured["kwargs"] = kwargs
        manifest_path = Path(str(args[args.index("-i") + 1]))
        captured["manifest_text"] = manifest_path.read_text(encoding="utf-8")
        return FakeProcess()

    monkeypatch.setattr("app.services.sync.asyncio.create_subprocess_exec", fake_create_subprocess_exec)

    dash_manifest = """
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet contentType="audio" mimeType="audio/mp4">
          <Representation bandwidth="128000">
            <BaseURL>https://cdn.example.com/audio-track.m4a?_nc_sid=9ca052&_nc_ht=scontent.example.com&_nc_ohc=demo&oh=00_TEST</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>
    """

    asyncio.run(
        manager._download_via_dash_manifest(  # type: ignore[attr-defined]
            dash_manifest=dash_manifest,
            output_path=tmp_path / "output.mp4",
            request_headers={
                "User-Agent": "Mozilla/Test",
                "Referer": "https://www.instagram.com/p/ABC123/",
                "Origin": "https://www.instagram.com",
                "Cookie": "sessionid=abc",
            },
            shortcode="ABC123",
            position=0,
        )
    )

    args = captured["args"]
    assert isinstance(args, tuple)
    assert "-allowed_extensions" in args
    assert args[args.index("-allowed_extensions") + 1] == "ALL"
    assert args[args.index("-c:v") + 1] == "libx264"
    assert args[args.index("-pix_fmt") + 1] == "yuv420p"
    assert (
        captured["manifest_text"]
        == """
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet contentType="audio" mimeType="audio/mp4">
          <Representation bandwidth="128000">
            <BaseURL>https://cdn.example.com/audio-track.m4a?_nc_sid=9ca052&amp;_nc_ht=scontent.example.com&amp;_nc_ohc=demo&amp;oh=00_TEST</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>
    """.strip()
    )


def test_download_and_upload_rejects_audio_only_track_for_video_media(monkeypatch, tmp_path: Path) -> None:
    """如果视频下载结果只有音频流，应明确报错，避免把音轨误存成 `.mp4` 视频。"""

    class FakeAsyncClient:
        """提供最小异步上下文能力，避免真实发起 HTTP 请求。"""

        def __init__(self, **_kwargs: object) -> None:
            """当前测试不需要记录初始化参数。"""

        async def __aenter__(self) -> FakeAsyncClient:
            """进入异步上下文管理器。"""

            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            """退出异步上下文管理器。"""

    monkeypatch.setattr("app.services.sync.httpx.AsyncClient", FakeAsyncClient)

    manager = SyncManager()
    manager._storage = SimpleNamespace(upload_file=lambda *_args, **_kwargs: None)  # type: ignore[assignment]
    manager._browser_service = SimpleNamespace(  # type: ignore[assignment]
        get_instagram_cookies=lambda: asyncio.sleep(0, result={"sessionid": "abc", "csrftoken": "csrf"}),
        get_user_agent=lambda: asyncio.sleep(0, result="Mozilla/Test"),
    )

    async def fake_download_media_to_temp_file(
        _client: object,
        _url: str,
        expected_media_type: str,
        shortcode: str,
        position: int,
        attempt: int,
    ) -> tuple[Path, str]:
        """返回一个被探测为“只有音频流”的假文件。"""

        _ = (shortcode, position, attempt)
        assert expected_media_type == "video"
        path = tmp_path / "audio-only.mp4"
        path.write_bytes(b"audio-only-track")
        return path, "audio/mp4"

    async def fake_probe_media_streams(_target: str) -> MediaProbeResult:
        """模拟下载结果只有音频流。"""

        return MediaProbeResult(has_video=False, has_audio=True, video_codec=None, audio_codec="aac")

    manager._download_media_to_temp_file = fake_download_media_to_temp_file  # type: ignore[method-assign]
    manager._probe_media_streams = fake_probe_media_streams  # type: ignore[method-assign]

    media = SimpleNamespace(
        position=0,
        media_type="video",
        source_url="https://cdn.example.com/bad-video.mp4",
        audio_url=None,
        mime_type="video/mp4",
    )

    try:
        asyncio.run(manager._download_and_upload("demo", "ABC123", "https://www.instagram.com/p/ABC123/", media))  # type: ignore[arg-type]
    except RuntimeError as exc:
        assert "不包含视频流" in str(exc)
    else:
        raise AssertionError("预期应拒绝把音频轨误存成视频。")


def test_merge_video_and_audio_uses_h264_transcode(monkeypatch, tmp_path: Path) -> None:
    """音视频合流命令应显式输出 H.264，而不是继续复制原始视频轨。"""

    manager = SyncManager()
    captured: dict[str, object] = {}

    class FakeProcess:
        """模拟成功退出的 `ffmpeg` 子进程。"""

        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            """返回空输出，表示 ffmpeg 成功完成。"""

            return b"", b""

    async def fake_create_subprocess_exec(*args: object, **kwargs: object) -> FakeProcess:
        """记录 ffmpeg 调用参数。"""

        captured["args"] = args
        captured["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr("app.services.sync.asyncio.create_subprocess_exec", fake_create_subprocess_exec)

    asyncio.run(
        manager._merge_video_and_audio(  # type: ignore[attr-defined]
            tmp_path / "video.mp4",
            tmp_path / "audio.m4a",
            tmp_path / "output.mp4",
            shortcode="ABC123",
            position=0,
        )
    )

    args = captured["args"]
    assert isinstance(args, tuple)
    assert args[args.index("-c:v") + 1] == "libx264"
    assert args[args.index("-pix_fmt") + 1] == "yuv420p"


def test_download_and_upload_transcodes_non_h264_video_before_upload(monkeypatch, tmp_path: Path) -> None:
    """最终待上传视频若不是 H.264，应先转码再上传。"""

    class FakeAsyncClient:
        """提供最小异步上下文能力，避免真实发起 HTTP 请求。"""

        def __init__(self, **_kwargs: object) -> None:
            """当前测试不需要记录初始化参数。"""

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            """退出异步上下文。"""

    monkeypatch.setattr("app.services.sync.httpx.AsyncClient", FakeAsyncClient)

    manager = SyncManager()
    uploaded: dict[str, object] = {}

    def fake_upload_file(object_key: str, local_path: Path, content_type: str | None = None) -> None:
        """记录最终上传的文件内容。"""

        uploaded["object_key"] = object_key
        uploaded["content_type"] = content_type
        uploaded["payload"] = local_path.read_bytes()

    manager._storage = SimpleNamespace(upload_file=fake_upload_file)  # type: ignore[assignment]
    manager._browser_service = SimpleNamespace(  # type: ignore[assignment]
        get_instagram_cookies=lambda: asyncio.sleep(0, result={"sessionid": "abc", "csrftoken": "csrf"}),
        get_user_agent=lambda: asyncio.sleep(0, result="Mozilla/Test"),
    )

    async def fake_download_media_to_temp_file(
        _client: object,
        _url: str,
        expected_media_type: str,
        shortcode: str,
        position: int,
        attempt: int,
    ) -> tuple[Path, str]:
        """返回一个已带音轨但 codec 为 VP9 的视频文件。"""

        _ = (shortcode, position, attempt)
        assert expected_media_type == "video"
        path = tmp_path / "video-source.mp4"
        path.write_bytes(b"vp9-video-with-audio" * 4096)
        return path, "video/mp4"

    async def fake_probe_media_streams(target: str) -> MediaProbeResult:
        """首次探测发现是 VP9，转码后变成 H.264。"""

        if target.endswith("transcoded-output.mp4"):
            return MediaProbeResult(has_video=True, has_audio=True, video_codec="h264", audio_codec="aac")
        return MediaProbeResult(has_video=True, has_audio=True, video_codec="vp9", audio_codec="aac")

    async def fake_transcode_video_to_h264(
        input_path: Path,
        output_path: Path,
        shortcode: str,
        position: int,
    ) -> None:
        """模拟 H.264 转码成功。"""

        assert input_path.read_bytes() == b"vp9-video-with-audio" * 4096
        assert shortcode == "ABC123"
        assert position == 0
        output_path.write_bytes(b"h264-video-with-audio" * 4096)

    def fake_create_temp_file_path(suffix: str = "") -> Path:
        """为转码结果提供稳定文件名，方便探测分支。"""

        assert suffix == ".mp4"
        return tmp_path / "transcoded-output.mp4"

    manager._download_media_to_temp_file = fake_download_media_to_temp_file  # type: ignore[method-assign]
    manager._probe_media_streams = fake_probe_media_streams  # type: ignore[method-assign]
    manager._transcode_video_to_h264 = fake_transcode_video_to_h264  # type: ignore[method-assign]
    manager._create_temp_file_path = fake_create_temp_file_path  # type: ignore[method-assign]

    media = SimpleNamespace(
        position=0,
        media_type="video",
        source_url="https://cdn.example.com/video-track.webm",
        audio_url=None,
        mime_type="video/webm",
    )

    object_key, file_size, checksum = asyncio.run(
        manager._download_and_upload("demo", "ABC123", "https://www.instagram.com/p/ABC123/", media)  # type: ignore[arg-type]
    )

    assert object_key == "instagram/demo/ABC123/00.mp4"
    assert file_size == len(b"h264-video-with-audio" * 4096)
    assert checksum
    assert uploaded["content_type"] == "video/mp4"
    assert uploaded["payload"] == b"h264-video-with-audio" * 4096


def test_parse_media_probe_result_detects_audio_and_video_streams() -> None:
    """`ffprobe` 的 JSON 输出应被正确折叠成音视频流摘要。"""

    manager = SyncManager()

    result = manager._parse_media_probe_result(  # type: ignore[attr-defined]
        """
        {
          "streams": [
            {"codec_type": "video", "codec_name": "vp9"},
            {"codec_type": "audio", "codec_name": "aac"}
          ]
        }
        """
    )

    assert result.has_video is True
    assert result.has_audio is True
    assert result.video_codec == "vp9"
    assert result.audio_codec == "aac"


def test_stored_video_object_lacks_audio_is_ignored_under_current_strategy() -> None:
    """已上传视频即便没有音轨，也不应再被视为必须重传的异常对象。"""

    manager = SyncManager()
    manager._storage = SimpleNamespace(  # type: ignore[assignment]
        is_public_read_enabled=lambda: True,
        build_public_object_url=lambda object_key: f"https://assets.example.com/{object_key}",
    )

    media = MediaItem(
        id=7,
        post_id=18,
        position=0,
        media_type="video",
        source_url="https://cdn.example.com/video.mp4",
        object_key="instagram/demo/ABC123/00.mp4",
        upload_status="uploaded",
        mime_type="video/mp4",
    )

    assert asyncio.run(manager._stored_video_object_lacks_audio(media)) is False  # type: ignore[attr-defined]


def test_refresh_post_summary_fields_uses_synced_media_even_when_relationship_not_updated() -> None:
    """帖子级摘要字段应基于本轮同步结果回写，而不是依赖 `post.media_items` 缓存。"""

    manager = SyncManager()
    manager._storage = SimpleNamespace(  # type: ignore[assignment]
        build_access_url=lambda _post_id, _media_id, object_key=None: f"https://assets.example.com/{object_key}"
    )

    post = Post(id=18, shortcode="ABC123", account_id=1, url="https://example.com/p/ABC123/", post_type="video")
    detail = CrawledPost(
        shortcode="ABC123",
        url="https://example.com/p/ABC123/",
        caption="正文",
        published_at=None,
        post_type="video",
        like_count=53,
        media_items=[
            CrawledMedia(
                position=0,
                media_type="video",
                source_url="https://cdn.example.com/video.mp4",
                preview_url="https://cdn.example.com/poster.jpg",
                mime_type="video/mp4",
            )
        ],
    )
    synced_media_items = [
        MediaItem(
            id=164,
            post_id=18,
            position=0,
            media_type="video",
            source_url="https://cdn.example.com/video.mp4",
            preview_url="https://cdn.example.com/poster.jpg",
            object_key="instagram/demo/ABC123/00.mp4",
            upload_status="uploaded",
            mime_type="video/mp4",
        )
    ]

    manager._refresh_post_summary_fields(post, detail, synced_media_items)  # type: ignore[attr-defined]

    assert post.storage_url == "https://assets.example.com/instagram/demo/ABC123/00.mp4"
    assert post.cover_url == "https://cdn.example.com/poster.jpg"
    assert post.video_url == "https://cdn.example.com/video.mp4"
    assert post.like_count == 53


def test_recover_interrupted_runs_resets_stale_running_state(monkeypatch) -> None:
    """服务启动时应把上次中断遗留的 `running` 状态恢复为可重试状态。"""

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)

    with session_factory() as session:
        account = Account(username="demo_user", mode="session", status="running")
        session.add(account)
        session.flush()
        session.add(CrawlRun(account_id=account.id, mode="session", status="running"))
        session.commit()

    monkeypatch.setattr("app.services.sync.get_session_factory", lambda: session_factory)

    manager = SyncManager()
    manager.recover_interrupted_runs()

    with session_factory() as session:
        account = session.scalar(select(Account).where(Account.username == "demo_user"))
        run = session.scalar(select(CrawlRun))

        assert account is not None
        assert run is not None
        assert account.status == "idle"
        assert account.last_error == "服务重启前的同步任务已中断，请重新触发同步。"
        assert run.status == "failed"
        assert run.error_summary == "服务重启前的同步任务已中断，请重新触发同步。"
        assert run.ended_at is not None


def test_upsert_post_marks_failure_but_allows_sync_loop_to_continue() -> None:
    """单条帖子失败时应只标记该帖子失败，而不是把异常继续抛给整轮同步。"""

    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, future=True)

    with Session(engine) as session:
        account = Account(username="demo_user", mode="public", status="idle")
        session.add(account)
        session.commit()
        session.refresh(account)

        manager = SyncManager()
        manager._storage = SimpleNamespace(object_exists=lambda _object_key: False)  # type: ignore[assignment]
        manager._crawler = SimpleNamespace(  # type: ignore[assignment]
            fetch_post_detail=lambda _url, _mode: asyncio.sleep(
                0,
                result=CrawledPost(
                    shortcode="ABC123",
                    url="https://www.instagram.com/p/ABC123/",
                    caption="正文",
                    published_at=None,
                    post_type="video",
                    media_items=[
                        CrawledMedia(
                            position=0,
                            media_type="video",
                            source_url="https://cdn.example.com/video.mp4",
                            audio_url=None,
                            preview_url="https://cdn.example.com/poster.jpg",
                            mime_type="video/mp4",
                        )
                    ],
                ),
            )
        )

        async def fake_sync_media_items(*_args: object, **_kwargs: object) -> list[MediaItem]:
            """模拟媒体同步失败。"""

            raise RuntimeError("下载失败")

        manager._sync_media_items = fake_sync_media_items  # type: ignore[method-assign]
        manager._build_failure_debug_context = lambda: asyncio.sleep(0, result={"crawler": "ok"})  # type: ignore[method-assign]

        stats = SimpleNamespace(scanned_posts=0, new_posts=0, recovered_posts=0, failed_posts=0)
        discovered = SimpleNamespace(
            shortcode="ABC123",
            url="https://www.instagram.com/p/ABC123/",
            published_at=None,
            post_type="video",
        )

        asyncio.run(manager._upsert_post(session, account, discovered, stats))  # type: ignore[arg-type]

        post = session.scalar(select(Post).where(Post.shortcode == "ABC123"))
        assert post is not None
        assert post.crawl_status == "failed"
        assert post.last_error == "下载失败"
        assert stats.failed_posts == 1
