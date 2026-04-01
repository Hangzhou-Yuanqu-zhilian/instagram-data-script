"""通用工具函数。

这里集中放置不依赖具体服务实例的纯函数，便于抓取、同步和测试共享同一套
URL 解析与文件处理逻辑。
"""

from __future__ import annotations

import base64
import html
import hashlib
import json
import mimetypes
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

_XML_ENTITY_PATTERN = re.compile(r"&(?!#\d+;|#x[0-9A-Fa-f]+;|[A-Za-z][A-Za-z0-9]+;)")
_UNSAFE_PATH_CHARS_PATTERN = re.compile(r"[^0-9A-Za-z._-]+")


def sha256_for_file(path: Path) -> str:
    """计算文件的 SHA256 值。"""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def guess_extension_from_url(source_url: str, fallback: str = ".bin") -> str:
    """根据媒体 URL 猜测文件扩展名。

    Instagram 的资源 URL 里并不总是包含稳定的后缀，
    因此这里同时尝试路径和 MIME 猜测，失败后退回到保底扩展名。
    """

    parsed = urlparse(source_url)
    suffix = Path(parsed.path).suffix
    if suffix:
        return suffix.lower()

    guessed = mimetypes.guess_extension(mimetypes.guess_type(source_url)[0] or "")
    return guessed or fallback


def compact_text(value: str | None, limit: int = 160) -> str:
    """生成适合列表展示的正文摘要。"""

    if not value:
        return "暂无正文"
    stripped = " ".join(value.split())
    return stripped if len(stripped) <= limit else f"{stripped[: limit - 1]}…"


def sanitize_path_component(value: str | None, fallback: str = "unknown") -> str:
    """把任意文本收敛为适合目录或文件名使用的安全片段。

    导出目录会直接以用户名、shortcode 等业务字段参与拼接路径。
    如果不先清洗，空白、斜杠和其他特殊字符很容易把导出结构破坏掉。
    """

    normalized = str(value or "").strip()
    if not normalized:
        return fallback

    sanitized = _UNSAFE_PATH_CHARS_PATTERN.sub("_", normalized).strip("._")
    return sanitized or fallback


def extract_instagram_urlgen_metadata(source_url: str) -> dict[str, object]:
    """解析 Instagram CDN 地址中的 `efg` 元数据。

    Instagram 在不少媒体 URL 里会把编码信息、比特率和资源类型塞进 `efg`
    这个 query 参数里。我们后续需要借它判断某个地址是“可直接播放的整段文件”，
    还是“仅包含视频轨的 DASH 资源”。

    Args:
        source_url: Instagram CDN 媒体地址。

    Returns:
        解码后的 JSON 字典；如果地址里没有 `efg` 或解码失败，返回空字典。
    """

    parsed = urlparse(source_url)
    encoded = parse_qs(parsed.query).get("efg", [""])[0].strip()
    if not encoded:
        return {}

    try:
        padded = encoded + ("=" * ((4 - len(encoded) % 4) % 4))
        raw = base64.urlsafe_b64decode(padded)
        payload = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}

    return payload if isinstance(payload, dict) else {}


def looks_like_instagram_dash_track(source_url: str) -> bool:
    """判断一个 Instagram 视频地址是否更像 DASH 单轨资源。

    目前我们遇到的“下载后视频无声”问题，根因就是把 Instagram 返回的
    DASH 纯视频轨当成了完整 MP4 下载。这里优先结合 `efg.vencode_tag`
    做判断，并保留对分片范围请求与 MPD 地址的兜底识别。

    Args:
        source_url: 需要判断的媒体地址。

    Returns:
        如果地址明显像 DASH 视频单轨，返回 `True`；否则返回 `False`。
    """

    normalized = source_url.strip().lower()
    if not normalized:
        return False
    if ".mpd" in normalized or "bytestart=" in normalized or "byteend=" in normalized:
        return True

    metadata = extract_instagram_urlgen_metadata(source_url)
    vencode_tag = str(metadata.get("vencode_tag") or "").lower()
    return "dash" in vencode_tag


def normalize_dash_manifest(manifest: str | None) -> str:
    """把 Instagram 返回的 DASH manifest 规范化成可解析的 XML 文本。

    Instagram 返回的 MPD 文本存在两类不稳定情况：
    1. 有时整个 XML 会先被 HTML 转义，需要先整体 `unescape` 才能恢复 `<MPD>`；
    2. 有时 `BaseURL` 里的 query string 直接带裸 `&`，浏览器播放器通常能容忍，
       但 `ElementTree` 和 `ffmpeg` 的 DASH demuxer 都会把它视为非法 XML。

    这里统一先恢复被整体转义的 XML，再只对“尚未编码成实体的 `&`”补成
    `&amp;`，避免把已经合法的 `&amp;` 再次双重转义。

    Args:
        manifest: 原始 DASH manifest 文本。

    Returns:
        适合继续交给 XML 解析器或 `ffmpeg` 的规范化结果；若原值不含 MPD，
        返回尽量保留原样的字符串，交由上游继续判断。
    """

    normalized = str(manifest or "").strip()
    if "<mpd" not in normalized.lower():
        normalized = html.unescape(normalized)
    if "<mpd" not in normalized.lower():
        return normalized
    return _XML_ENTITY_PATTERN.sub("&amp;", normalized)
