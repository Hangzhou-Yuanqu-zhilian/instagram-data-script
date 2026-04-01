"""Instagram 抓取器的纯函数测试。

这些测试聚焦 Playwright 网络响应到领域对象的转换逻辑，避免把真实网络请求带入单元测试：
1. GraphQL 风格的帖子摘要是否能稳定转换成 `DiscoveredPost`；
2. 详情候选对象是否能正确拆成图片/视频列表；
3. 帖子类型推断是否覆盖图片、视频和轮播三种形态。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from app.domain import CrawledMedia, CrawledPost
from app.services.crawler import InstagramCrawler


def test_normalize_discovered_post_returns_domain_object() -> None:
    """帖子摘要应被转换成同步流程可直接消费的领域对象。"""

    crawler = InstagramCrawler()
    discovered = crawler._normalize_candidate_to_post(  # type: ignore[attr-defined]
        {
            "shortcode": "ABC123",
            "taken_at_timestamp": int(datetime(2026, 3, 31, 10, 15, tzinfo=timezone.utc).timestamp()),
            "__typename": "GraphImage",
            "display_url": "https://cdn.example.com/a.jpg",
        }
    )

    assert discovered is not None
    assert discovered.shortcode == "ABC123"
    assert discovered.post_type == "image"
    assert discovered.published_at is not None


def test_extract_media_items_handles_carousel_resources() -> None:
    """轮播帖子应拆出多个媒体项，并保留各自的媒体类型。"""

    crawler = InstagramCrawler()
    media_items = [
        crawler._build_media_item_from_candidate(  # type: ignore[attr-defined]
            {"media_type": 1, "display_url": "https://cdn.example.com/a.jpg"},
            0,
        ),
        crawler._build_media_item_from_candidate(  # type: ignore[attr-defined]
            {"media_type": 2, "video_url": "https://cdn.example.com/b.mp4", "thumbnail_url": "https://cdn.example.com/b.jpg"},
            1,
        ),
    ]

    assert len(media_items) == 2
    assert media_items[0].media_type == "image"
    assert media_items[1].media_type == "video"


def test_build_media_item_from_candidate_extracts_audio_url_from_dash_manifest() -> None:
    """视频节点若只给出 DASH 单独视频轨，应尽量从 manifest 中补出音轨。"""

    crawler = InstagramCrawler()

    media = crawler._build_media_item_from_candidate(  # type: ignore[attr-defined]
        {
            "media_type": 2,
            "video_url": "https://cdn.example.com/video-track.mp4?bytestart=0&byteend=999",
            "thumbnail_url": "https://cdn.example.com/poster.jpg",
            "video_dash_manifest": """
            <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
              <Period>
                <AdaptationSet contentType="video" mimeType="video/mp4">
                  <Representation bandwidth="800000" width="720" height="1280">
                    <BaseURL>https://cdn.example.com/video-track.mp4</BaseURL>
                  </Representation>
                </AdaptationSet>
                <AdaptationSet contentType="audio" mimeType="audio/mp4">
                  <Representation bandwidth="128000">
                    <BaseURL>https://cdn.example.com/audio-track.m4a</BaseURL>
                  </Representation>
                </AdaptationSet>
              </Period>
            </MPD>
            """,
        },
        0,
    )

    assert media.source_url == "https://cdn.example.com/video-track.mp4"
    assert media.audio_url == "https://cdn.example.com/audio-track.m4a"
    assert media.dash_manifest is not None


def test_pick_stream_url_from_dash_manifest_supports_representation_mime_type_and_nested_base_url() -> None:
    """DASH 解析应支持 `Representation` 自带媒体类型，并能拼接多层相对 `BaseURL`。"""

    crawler = InstagramCrawler()
    manifest = """
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <BaseURL>https://cdn.example.com/root/</BaseURL>
      <Period>
        <BaseURL>session-42/</BaseURL>
        <AdaptationSet>
          <BaseURL>media/</BaseURL>
          <Representation mimeType="video/mp4" bandwidth="800000" width="720" height="1280">
            <BaseURL>video-track.mp4</BaseURL>
          </Representation>
        </AdaptationSet>
        <AdaptationSet>
          <Representation mimeType="audio/mp4" bandwidth="128000">
            <BaseURL>audio-track.m4a</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>
    """

    video_url = crawler._pick_stream_url_from_dash_manifest(  # type: ignore[attr-defined]
        manifest,
        media_kind="video",
    )
    audio_url = crawler._pick_stream_url_from_dash_manifest(  # type: ignore[attr-defined]
        manifest,
        media_kind="audio",
    )

    assert video_url == "https://cdn.example.com/root/session-42/media/video-track.mp4"
    assert audio_url == "https://cdn.example.com/root/session-42/audio-track.m4a"


def test_pick_stream_url_from_dash_manifest_preserves_xml_escaped_query_params() -> None:
    """解析 MPD 时不应先整体 unescape，否则会把带 `&amp;` 的合法 XML 弄坏。"""

    crawler = InstagramCrawler()
    manifest = """
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet contentType="audio" mimeType="audio/mp4">
          <Representation bandwidth="128000">
            <BaseURL>https://cdn.example.com/audio-track.m4a?foo=1&amp;bar=2</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>
    """

    audio_url = crawler._pick_stream_url_from_dash_manifest(  # type: ignore[attr-defined]
        manifest,
        media_kind="audio",
    )

    assert audio_url == "https://cdn.example.com/audio-track.m4a?foo=1&bar=2"


def test_pick_stream_url_from_dash_manifest_tolerates_bare_ampersands_in_query_params() -> None:
    """解析 MPD 时应补齐裸 `&`，避免 Instagram 的 query string 把 XML 解析打断。"""

    crawler = InstagramCrawler()
    manifest = """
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

    audio_url = crawler._pick_stream_url_from_dash_manifest(  # type: ignore[attr-defined]
        manifest,
        media_kind="audio",
    )

    assert (
        audio_url
        == "https://cdn.example.com/audio-track.m4a?_nc_sid=9ca052&_nc_ht=scontent.example.com&_nc_ohc=demo&oh=00_TEST"
    )


def test_infer_post_type_from_media_prefers_carousel_then_video() -> None:
    """帖子类型推断应优先识别轮播，其次识别视频。"""

    crawler = InstagramCrawler()

    assert crawler._infer_post_type_from_candidate({"media_type": 8, "carousel_media": [{}, {}]}) == "carousel"  # type: ignore[attr-defined]
    assert crawler._infer_post_type_from_candidate({"media_type": 2, "product_type": "clips", "video_url": "https://cdn.example.com/b.mp4"}) == "video"  # type: ignore[attr-defined]
    assert crawler._infer_post_type_from_candidate({"media_type": 1, "display_url": "https://cdn.example.com/a.jpg"}) == "image"  # type: ignore[attr-defined]


def test_pick_first_candidate_url_prefers_non_dash_video_variant() -> None:
    """视频候选排序不应盲目偏向更大尺寸的 DASH 单独视频轨。"""

    crawler = InstagramCrawler()

    best = crawler._pick_first_candidate_url(  # type: ignore[attr-defined]
        [
            {
                "url": "https://cdn.example.com/video-dash.mp4?bytestart=0&byteend=999",
                "width": 1080,
                "height": 1920,
            },
            {
                "url": "https://cdn.example.com/video-progressive.mp4",
                "width": 720,
                "height": 1280,
            },
        ],
        media_kind="video",
    )

    assert best == "https://cdn.example.com/video-progressive.mp4"


def test_replace_unfetchable_media_sources_uses_observed_network_urls() -> None:
    """当 DOM 只给出 `blob:` 地址时，应回填成网络层观察到的真实媒体地址。"""

    crawler = InstagramCrawler()
    replaced = crawler._replace_unfetchable_media_sources(  # type: ignore[attr-defined]
        [
            crawler._normalize_media_items_from_dom(  # type: ignore[attr-defined]
                [
                    {
                        "media_type": "video",
                        "source_url": "blob:https://www.instagram.com/demo",
                        "preview_url": "https://cdn.example.com/poster.jpg",
                    }
                ]
            )[0]
        ],
        {"image": [], "video": ["https://cdn.example.com/video.mp4"]},
    )

    assert replaced[0].source_url == "https://cdn.example.com/video.mp4"


def test_normalize_observed_media_responses_keeps_audio_tracks() -> None:
    """运行时观测到的独立音轨地址应单独保留下来，供后续视频合流使用。"""

    crawler = InstagramCrawler()
    observed = crawler._normalize_observed_media_responses(  # type: ignore[attr-defined]
        [
            {"url": "https://cdn.example.com/video.mp4?bytestart=0&byteend=999", "content_type": "video/mp4"},
            {"url": "https://cdn.example.com/audio-track.m4a", "content_type": "audio/mp4"},
            {"url": "https://cdn.example.com/poster.jpg", "content_type": "image/jpeg"},
        ]
    )

    assert observed["video"] == ["https://cdn.example.com/video.mp4"]
    assert observed["audio"] == ["https://cdn.example.com/audio-track.m4a"]
    assert observed["image"] == ["https://cdn.example.com/poster.jpg"]


def test_normalize_media_items_from_dom_backfills_audio_url_from_dash_manifest() -> None:
    """DOM 兜底结果即便没直接拿到音轨 URL，也应尝试从 MPD 中补齐。"""

    crawler = InstagramCrawler()
    items = crawler._normalize_media_items_from_dom(  # type: ignore[attr-defined]
        [
            {
                "media_type": "video",
                "source_url": "https://cdn.example.com/video-track.mp4?bytestart=0&byteend=999",
                "dash_manifest": """
                <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
                  <Period>
                    <AdaptationSet contentType="video" mimeType="video/mp4">
                      <Representation bandwidth="800000" width="720" height="1280">
                        <BaseURL>https://cdn.example.com/video-track.mp4</BaseURL>
                      </Representation>
                    </AdaptationSet>
                    <AdaptationSet contentType="audio" mimeType="audio/mp4">
                      <Representation bandwidth="128000">
                        <BaseURL>https://cdn.example.com/audio-track.m4a</BaseURL>
                      </Representation>
                    </AdaptationSet>
                  </Period>
                </MPD>
                """,
                "preview_url": "https://cdn.example.com/poster.jpg",
            }
        ]
    )

    assert items[0].source_url == "https://cdn.example.com/video-track.mp4"
    assert items[0].audio_url == "https://cdn.example.com/audio-track.m4a"
    assert items[0].dash_manifest is not None


def test_replace_unfetchable_media_sources_collapses_same_reel_variants() -> None:
    """同一条 Reel 的多码率变体不应被保留成多个媒体项。"""

    crawler = InstagramCrawler()
    dash_manifest = """
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet contentType="video" mimeType="video/mp4">
          <Representation bandwidth="300000" width="360" height="640">
            <BaseURL>https://cdn.example.com/video-low.mp4</BaseURL>
          </Representation>
          <Representation bandwidth="900000" width="720" height="1280">
            <BaseURL>https://cdn.example.com/video-high.mp4</BaseURL>
          </Representation>
        </AdaptationSet>
        <AdaptationSet contentType="audio" mimeType="audio/mp4">
          <Representation bandwidth="128000">
            <BaseURL>https://cdn.example.com/audio-track.m4a</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>
    """

    replaced = crawler._replace_unfetchable_media_sources(  # type: ignore[attr-defined]
        [
            CrawledMedia(
                position=0,
                media_type="video",
                source_url="https://cdn.example.com/video-low.mp4",
                audio_url=None,
                dash_manifest=dash_manifest,
                preview_url="https://cdn.example.com/poster.jpg",
                mime_type="video/mp4",
            ),
            CrawledMedia(
                position=1,
                media_type="video",
                source_url="https://cdn.example.com/video-high.mp4",
                audio_url=None,
                dash_manifest=dash_manifest,
                preview_url="https://cdn.example.com/poster.jpg",
                mime_type="video/mp4",
            ),
        ],
        {"image": [], "video": [], "audio": []},
    )

    assert len(replaced) == 1
    assert replaced[0].position == 0
    assert replaced[0].source_url == "https://cdn.example.com/video-high.mp4"
    assert replaced[0].audio_url == "https://cdn.example.com/audio-track.m4a"


def test_replace_unfetchable_media_sources_backfills_audio_url_from_observed_media() -> None:
    """当详情结构没给出音轨时，应尽量把运行时观察到的音轨回填到视频媒体项。"""

    crawler = InstagramCrawler()
    replaced = crawler._replace_unfetchable_media_sources(  # type: ignore[attr-defined]
        [
            CrawledMedia(
                position=0,
                media_type="video",
                source_url="blob:https://www.instagram.com/demo",
                audio_url=None,
                preview_url="https://cdn.example.com/poster.jpg",
                mime_type="video/mp4",
            )
        ],
        {
            "image": [],
            "video": ["https://cdn.example.com/video.mp4"],
            "audio": ["https://cdn.example.com/audio-track.m4a"],
        },
    )

    assert replaced[0].source_url == "https://cdn.example.com/video.mp4"
    assert replaced[0].audio_url == "https://cdn.example.com/audio-track.m4a"


def test_extract_shortcode_strips_query_string_from_permalink_url() -> None:
    """候选里若只给 permalink URL，也应能提取干净的 shortcode。"""

    crawler = InstagramCrawler()

    shortcode = crawler._extract_shortcode_from_candidate(  # type: ignore[attr-defined]
        {
            "permalink_url": "https://www.instagram.com/reel/DWiIkK7jAfS/?utm_source=ig_web_copy_link",
            "video_dash_manifest": "<MPD></MPD>",
        }
    )

    assert shortcode == "DWiIkK7jAfS"


def test_extract_caption_from_meta_description_prefers_tail_text() -> None:
    """元描述里带统计信息时，应尽量拆出真正的正文部分。"""

    crawler = InstagramCrawler()

    caption = crawler._extract_caption_from_meta_description(  # type: ignore[attr-defined]
        '53 likes, 2 comments - demo_user on March 31, 2026: "这是正文内容"'
    )

    assert caption == "这是正文内容"


def test_normalize_caption_text_drops_translation_and_placeholder_text() -> None:
    """正文清洗应过滤翻译按钮与仅包含标点的占位内容。"""

    crawler = InstagramCrawler()

    assert crawler._normalize_caption_text("查看翻译") == ""  # type: ignore[attr-defined]
    assert crawler._normalize_caption_text(".") == ""  # type: ignore[attr-defined]
    assert crawler._normalize_caption_text("プルプルしてますか？") == "プルプルしてますか？"  # type: ignore[attr-defined]


def test_pick_richer_caption_from_object_prefers_real_dom_caption() -> None:
    """新版详情 DOM 返回多条候选时，应选出真正的作者正文。"""

    crawler = InstagramCrawler()

    caption = crawler._pick_richer_caption_from_object(  # type: ignore[attr-defined]
        [
            "查看翻译",
            "17小时",
            "プルプルしてますか？",
            ".",
        ]
    )

    assert caption == "プルプルしてますか？"


def test_extract_like_count_from_meta_description_reads_likes() -> None:
    """元描述里出现 likes 时，应能提取点赞数。"""

    crawler = InstagramCrawler()

    like_count = crawler._extract_like_count_from_text(  # type: ignore[attr-defined]
        '53 likes, 2 comments - demo_user on March 31, 2026: "这是正文内容"'
    )

    assert like_count == 53


def test_looks_like_video_file_rejects_cover_image() -> None:
    """视频地址判定不应把封面 JPG 误判成真实视频文件。"""

    crawler = InstagramCrawler()

    assert crawler._looks_like_video_file("https://cdn.example.com/video.mp4") is True  # type: ignore[attr-defined]
    assert crawler._looks_like_video_file("https://cdn.example.com/cover.jpg") is False  # type: ignore[attr-defined]


def test_normalize_media_url_strips_partial_range_query_from_video() -> None:
    """视频分片 URL 应去掉 `bytestart` / `byteend` 后再落库。"""

    crawler = InstagramCrawler()

    normalized = crawler._normalize_media_url(  # type: ignore[attr-defined]
        "https://cdn.example.com/video.mp4?foo=bar&bytestart=0&byteend=817",
        "video",
    )

    assert normalized == "https://cdn.example.com/video.mp4?foo=bar"


def test_merge_post_details_prefers_real_video_and_longer_caption() -> None:
    """多路详情合并时，应优先保留真实视频地址和更完整的正文。"""

    crawler = InstagramCrawler()

    merged = crawler._merge_post_details(  # type: ignore[attr-defined]
        fallback_shortcode="ABC123",
        fallback_url="https://www.instagram.com/p/ABC123/",
        details=[
            CrawledPost(
                shortcode="ABC123",
                url="https://www.instagram.com/p/ABC123/",
                caption=None,
                published_at=None,
                post_type="video",
                media_items=[
                    CrawledMedia(
                        position=0,
                        media_type="video",
                        source_url="https://cdn.example.com/cover.jpg",
                        preview_url="https://cdn.example.com/cover.jpg",
                        mime_type="video/mp4",
                    )
                ],
            ),
            CrawledPost(
                shortcode="ABC123",
                url="https://www.instagram.com/p/ABC123/",
                caption="这是更完整的帖子正文",
                published_at=datetime(2026, 3, 31, 10, 15, tzinfo=timezone.utc),
                post_type="video",
                media_items=[],
            ),
        ],
        observed_media={"image": [], "video": ["https://video.cdn.example.com/real.mp4"]},
    )

    assert merged.caption == "这是更完整的帖子正文"
    assert merged.media_items[0].source_url == "https://video.cdn.example.com/real.mp4"


def test_extract_ld_json_summary_reads_video_object() -> None:
    """JSON-LD 里存在 `VideoObject` 时，应能提取真实视频与正文。"""

    crawler = InstagramCrawler()

    summary = crawler._extract_ld_json_summary(  # type: ignore[attr-defined]
        [
            """
            {
              "@context": "https://schema.org",
              "@type": "VideoObject",
              "description": "这是 JSON-LD 正文",
              "uploadDate": "2026-03-31T10:15:00+00:00",
              "contentUrl": "https://video.cdn.example.com/clip.mp4",
              "thumbnailUrl": "https://image.cdn.example.com/poster.jpg"
            }
            """
        ]
    )

    assert summary["caption"] == "这是 JSON-LD 正文"
    assert summary["source_url"] == "https://video.cdn.example.com/clip.mp4"
    assert summary["preview_url"] == "https://image.cdn.example.com/poster.jpg"
    assert summary["media_type"] == "video"


def test_filter_non_content_media_items_drops_extra_images_for_video_posts() -> None:
    """视频帖子只应保留视频媒体，不应再把头像或封面图当成独立下载项。"""

    crawler = InstagramCrawler()

    media_items = crawler._filter_non_content_media_items(  # type: ignore[attr-defined]
        [
            CrawledMedia(
                position=0,
                media_type="video",
                source_url="https://video.cdn.example.com/clip.mp4",
                preview_url="https://image.cdn.example.com/poster.jpg",
                mime_type="video/mp4",
            ),
            CrawledMedia(
                position=1,
                media_type="image",
                source_url="https://image.cdn.example.com/profile_pic.jpg",
                preview_url="https://image.cdn.example.com/profile_pic.jpg",
                mime_type="image/jpeg",
            ),
        ]
    )

    assert len(media_items) == 1
    assert media_items[0].media_type == "video"


def test_filter_non_content_media_items_keeps_real_images_for_image_posts() -> None:
    """纯图片帖子不应因为过滤规则丢掉真实内容图。"""

    crawler = InstagramCrawler()

    media_items = crawler._filter_non_content_media_items(  # type: ignore[attr-defined]
        [
            CrawledMedia(
                position=0,
                media_type="image",
                source_url="https://image.cdn.example.com/post-content.jpg",
                preview_url="https://image.cdn.example.com/post-content.jpg",
                mime_type="image/jpeg",
            ),
        ]
    )

    assert len(media_items) == 1
    assert media_items[0].source_url == "https://image.cdn.example.com/post-content.jpg"


def test_flush_response_tasks_cancels_slow_tasks_without_blocking_main_flow() -> None:
    """慢响应任务应被取消，而不是把整轮抓取一直卡住。"""

    crawler = InstagramCrawler()

    async def run() -> None:
        fast_task = asyncio.create_task(asyncio.sleep(0))
        slow_task = asyncio.create_task(asyncio.sleep(30))

        await crawler._flush_response_tasks([fast_task, slow_task])  # type: ignore[attr-defined]

        assert fast_task.done() is True
        assert slow_task.cancelled() is True

    asyncio.run(run())
