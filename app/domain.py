"""抓取与同步流程共享的数据对象。

这些类型不直接绑定数据库，主要用于在抓取器、下载器和同步器之间
传递解析后的帖子与媒体信息，降低服务层耦合度。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(slots=True)
class CrawledMedia:
    """抓取到的单个媒体项。

    Attributes:
        position: 媒体在帖子中的顺序。
        media_type: 媒体类型，当前为 `image` 或 `video`。
        source_url: 主要下载地址。
        audio_url: 独立音轨地址；当视频本体无音轨时可用于后续合流。
        dash_manifest: 原始 DASH MPD 文本；当站点以分片流提供视频时，可交给
            `ffmpeg` 直接按清单拉取音视频轨。
        preview_url: 封面或预览图地址。
        mime_type: 抓取阶段推断出的 MIME 类型。
    """

    position: int
    media_type: str
    source_url: str
    audio_url: str | None = None
    dash_manifest: str | None = None
    preview_url: str | None = None
    mime_type: str | None = None


@dataclass(slots=True)
class CrawledPost:
    """抓取到的帖子详情。"""

    shortcode: str
    url: str
    caption: str | None
    published_at: datetime | None
    post_type: str
    like_count: int | None = None
    media_items: list[CrawledMedia] = field(default_factory=list)


@dataclass(slots=True)
class DiscoveredPost:
    """在账号列表页发现的帖子摘要。"""

    shortcode: str
    url: str
    published_at: datetime | None = None
    post_type: str = "post"
