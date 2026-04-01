"""Instagram 抓取服务。

当前实现只保留 Playwright，一切数据都来自真实浏览器上下文：
1. Playwright 浏览器负责人工登录和保持登录态；
2. 抓取时优先解析 Instagram 前端真实发出的 JSON 响应；
3. 当网络响应里暂时没有拿到足够数据时，再用页面 DOM 和元信息做最后兜底。

这样做虽然比直接走第三方库更慢，但更贴近真实用户访问路径，
也更容易避免持续性的 429 和 DOM 渲染时机差异。
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from playwright.async_api import Page, Response

from app.config import get_settings
from app.domain import CrawledMedia, CrawledPost, DiscoveredPost
from app.services.browser import BrowserSessionService, InstagramLoginTimeoutError, get_browser_session_service
from app.utils import extract_instagram_urlgen_metadata, looks_like_instagram_dash_track, normalize_dash_manifest

logger = logging.getLogger(__name__)


class InstagramLoginRequiredError(RuntimeError):
    """表示当前抓取请求需要先完成 Instagram 登录。"""


class InstagramCrawler:
    """负责使用 Playwright 浏览器抓取账号帖子索引与详情。"""

    def __init__(self, browser_service: BrowserSessionService | None = None) -> None:
        """初始化抓取器。

        Args:
            browser_service: 浏览器会话服务。未传入时使用进程级共享实例。
        """

        self._settings = get_settings()
        self._browser_service = browser_service or get_browser_session_service()
        logger.info("InstagramCrawler 已初始化。 timeout=%ss", self._settings.request_timeout)

    async def fetch_profile_posts(self, username: str, mode: str) -> list[DiscoveredPost]:
        """抓取某个账号的帖子列表。

        Args:
            username: 目标 Instagram 用户名。
            mode: 当前保留的抓取模式字段。

        Returns:
            发现的帖子摘要列表。
        """

        logger.info("准备抓取账号帖子列表。 username=%s mode=%s", username, mode)
        await self._ensure_browser_login()
        page = await self._browser_service.new_page()
        response_payloads, _media_responses, response_tasks, response_handler = self._create_response_collector()

        page.on("response", response_handler)
        try:
            await page.goto(f"https://www.instagram.com/{username}/", wait_until="domcontentloaded")
            await self._ensure_not_redirected_to_login(page)
            await self._wait_for_profile_page_settle(page)
            posts = await self._collect_profile_posts_from_dom(page)
            if posts:
                logger.info("已从首页 DOM 提取到第一页帖子。 username=%s count=%s", username, len(posts))
                return posts[: self._settings.sync_max_posts]

            await self._flush_response_tasks(response_tasks)
            posts = self._extract_posts_from_payloads(response_payloads)
            logger.info("首页 DOM 未拿全帖子，回退到网络响应候选。 username=%s count=%s", username, len(posts))
            return posts[: self._settings.sync_max_posts]
        finally:
            page.remove_listener("response", response_handler)

    async def fetch_post_detail(self, url: str, mode: str) -> CrawledPost:
        """抓取单条帖子详情。

        Args:
            url: 目标帖子地址。
            mode: 当前保留的抓取模式字段。

        Returns:
            结构化的帖子详情，包括正文、发布时间和媒体列表。
        """

        logger.info("准备抓取帖子详情。 url=%s mode=%s", url, mode)
        await self._ensure_browser_login()
        page = await self._browser_service.new_page()
        shortcode = self._extract_shortcode(url)
        response_payloads, media_responses, response_tasks, response_handler = self._create_response_collector()

        page.on("response", response_handler)
        try:
            await page.goto(url, wait_until="domcontentloaded")
            await self._ensure_not_redirected_to_login(page)
            await self._prime_detail_media(page)
            await page.wait_for_timeout(2500)
            await self._flush_response_tasks(response_tasks)
            observed_media = self._normalize_observed_media_responses(media_responses)
            observed_media = await self._merge_runtime_media_entries(page, observed_media)

            network_detail: CrawledPost | None = None
            candidates = self._extract_detail_candidates(response_payloads, shortcode)
            if candidates:
                network_detail = self._build_post_detail_from_candidates(candidates, fallback_shortcode=shortcode)
                network_detail.media_items = self._replace_unfetchable_media_sources(network_detail.media_items, observed_media)
                network_detail.caption = network_detail.caption or await self._extract_caption_from_page_metadata(page)
                logger.info(
                    "已从网络响应中解析帖子详情候选。 shortcode=%s media_count=%s has_caption=%s",
                    network_detail.shortcode,
                    len(network_detail.media_items),
                    bool(network_detail.caption),
                )
            else:
                logger.warning("网络响应未提取到帖子详情，将继续合并页面元信息与 DOM 结果。 shortcode=%s", shortcode)

            metadata_detail = await self._collect_post_detail_from_page_metadata(page, shortcode)
            dom_detail = await self._collect_post_detail_from_dom(page, shortcode, observed_media)
            detail = self._merge_post_details(
                fallback_shortcode=shortcode,
                fallback_url=url,
                details=[network_detail, metadata_detail, dom_detail],
                observed_media=observed_media,
            )
            logger.info(
                "帖子详情抓取完成。 shortcode=%s media_count=%s has_caption=%s observed_video=%s observed_audio=%s media_with_audio=%s media_with_manifest=%s",
                detail.shortcode,
                len(detail.media_items),
                bool(detail.caption),
                len(observed_media.get("video", [])),
                len(observed_media.get("audio", [])),
                sum(1 for item in detail.media_items if item.audio_url),
                sum(1 for item in detail.media_items if item.dash_manifest),
            )
            return detail
        finally:
            page.remove_listener("response", response_handler)

    async def get_debug_snapshot(self) -> dict[str, object]:
        """返回当前 Playwright 浏览器与登录态的调试快照。"""

        status = await self._browser_service.get_status()
        cookies = await self._browser_service.get_instagram_cookies()
        return {
            **status,
            "cookie_keys": sorted(cookies.keys()),
            "has_sessionid": bool(cookies.get("sessionid")),
            "has_csrftoken": bool(cookies.get("csrftoken")),
        }

    async def _ensure_browser_login(self) -> None:
        """确认抓取开始前已经具备登录态。"""

        try:
            await self._browser_service.ensure_logged_in(wait_for_user=False)
        except InstagramLoginTimeoutError as exc:
            raise InstagramLoginRequiredError("当前浏览器尚未登录 Instagram，请先完成登录。") from exc

    async def _wait_for_profile_page_settle(self, page: Page) -> None:
        """等待个人主页首屏内容稳定。

        用户现在只需要第一页数据，这里不再主动滚动加载后续分页。
        """

        await page.wait_for_timeout(2500)

    def _create_response_collector(
        self,
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[asyncio.Task[None]], Any]:
        """创建页面网络响应收集器。

        Returns:
            `payloads`、`media_responses`、`tasks` 和可直接传给 `page.on("response", ...)` 的事件处理器。
        """

        payloads: list[dict[str, Any]] = []
        media_responses: list[dict[str, str]] = []
        tasks: list[asyncio.Task[None]] = []

        def handle_response(response: Response) -> None:
            tasks.append(asyncio.create_task(self._maybe_store_response(response, payloads, media_responses)))

        return payloads, media_responses, tasks, handle_response

    async def _maybe_store_response(
        self,
        response: Response,
        payloads: list[dict[str, Any]],
        media_responses: list[dict[str, str]],
    ) -> None:
        """按规则缓存 Instagram 的 JSON 响应与媒体响应。"""

        try:
            normalized_url = response.url.lower()
            is_instagram_json_origin = "instagram.com" in normalized_url
            is_instagram_media_origin = any(
                marker in normalized_url for marker in ("instagram.com", "cdninstagram.com", "fbcdn.net")
            )
            if not is_instagram_json_origin and not is_instagram_media_origin:
                return

            content_type = response.headers.get("content-type", "").lower()
            if is_instagram_media_origin and response.url.startswith(("http://", "https://")) and (
                content_type.startswith("image/") or content_type.startswith("video/") or content_type.startswith("audio/")
            ):
                media_responses.append(
                    {
                        "url": response.url,
                        "content_type": content_type,
                    }
                )

            if not is_instagram_json_origin:
                return

            if "json" not in content_type and not any(
                marker in response.url for marker in ("/api/", "graphql/query", "__a=1")
            ):
                return

            # Instagram 某些接口会把响应保持较长时间，甚至在媒体预加载时迟迟不结束。
            # 这里的网络解析只用于“尽量补充线索”，不是主流程硬依赖，因此必须限制单个
            # 响应体的等待时间，避免一条慢响应把整轮帖子详情抓取挂住。
            payload = await asyncio.wait_for(
                response.json(),
                timeout=self._response_body_parse_timeout_seconds(),
            )
            if not isinstance(payload, (dict, list)):
                return

            payloads.append(
                {
                    "url": response.url,
                    "payload": payload,
                }
            )
        except asyncio.TimeoutError:
            logger.debug("Instagram JSON 响应体读取超时，已跳过。 url=%s", response.url)
        except Exception:  # noqa: BLE001
            logger.debug("忽略无法解析的 Instagram 响应。 url=%s", response.url)

    async def _flush_response_tasks(self, tasks: list[asyncio.Task[None]]) -> None:
        """等待当前已创建的响应收集任务完成。

        网络响应收集只负责补充帖子线索，不应该无限阻塞抓取主流程。
        因此这里采用“有限等待 + 取消剩余任务”的策略：能解析完的继续使用，
        超时未结束的直接跳过，并把原因写入日志，避免单条慢响应拖死整个账号同步。
        """

        if not tasks:
            return
        timeout_seconds = self._response_collection_wait_timeout_seconds()
        logger.info("开始等待网络响应解析任务结束。 task_count=%s timeout=%ss", len(tasks), timeout_seconds)
        done, pending = await asyncio.wait(list(tasks), timeout=timeout_seconds)
        if done:
            await asyncio.gather(*done, return_exceptions=True)
        if not pending:
            logger.info("网络响应解析任务已全部完成。 task_count=%s", len(done))
            return

        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        logger.warning(
            "部分网络响应解析任务超时，已取消剩余任务并继续抓取。 total=%s done=%s cancelled=%s timeout=%ss",
            len(tasks),
            len(done),
            len(pending),
            timeout_seconds,
        )

    def _response_body_parse_timeout_seconds(self) -> float:
        """返回单个响应体允许解析的最长秒数。

        这里故意把上限压得比全局请求超时更短，因为响应体解析只是补充信息，
        即使跳过，也还有 DOM、页面元信息和已观察到的媒体请求作为兜底。
        """

        return max(2.0, min(float(self._settings.request_timeout), 4.0))

    def _response_collection_wait_timeout_seconds(self) -> float:
        """返回整批响应收集任务允许等待的最长秒数。"""

        return max(3.0, min(float(self._settings.request_timeout), 8.0))

    def _extract_posts_from_payloads(self, payloads: list[dict[str, Any]]) -> list[DiscoveredPost]:
        """从一组 Instagram JSON 响应里尽量提取帖子摘要。"""

        collected: dict[str, DiscoveredPost] = {}
        for item in payloads:
            for candidate in self._iter_candidate_objects(item.get("payload")):
                post = self._normalize_candidate_to_post(candidate)
                if post is not None:
                    collected.setdefault(post.shortcode, post)
                    if len(collected) >= self._settings.sync_max_posts:
                        return list(collected.values())
        return list(collected.values())

    def _extract_detail_candidates(self, payloads: list[dict[str, Any]], shortcode: str) -> list[dict[str, Any]]:
        """从 JSON 响应中找出与目标 shortcode 对应的帖子详情候选对象。"""

        matches: list[dict[str, Any]] = []
        for item in payloads:
            for candidate in self._iter_candidate_objects(item.get("payload")):
                if self._extract_shortcode_from_candidate(candidate) == shortcode:
                    matches.append(candidate)
        return sorted(matches, key=self._detail_candidate_score, reverse=True)

    def _detail_candidate_score(self, candidate: dict[str, Any]) -> int:
        """给详情候选对象打分，优先选择信息最完整的那个。"""

        media_nodes = self._extract_media_nodes(candidate)
        score = 0
        score += len(media_nodes) * 10
        score += sum(1 for node in media_nodes if self._is_video_candidate(node)) * 3
        if self._resolve_caption_from_candidate(candidate):
            score += 5
        if self._resolve_datetime_from_candidate(candidate) is not None:
            score += 2
        return score

    async def _collect_profile_posts_from_dom(self, page: Page) -> list[DiscoveredPost]:
        """从账号主页首屏 DOM 提取帖子列表。"""

        raw_posts = await page.locator('main a[href*="/p/"], main a[href*="/reel/"]').evaluate_all(
            """
            (anchors) => anchors.map((anchor) => {
              const href = anchor.getAttribute("href") || anchor.href || "";
              const match = href.match(/\\/(p|reel)\\/([^/?#]+)/);
              if (!match) {
                return null;
              }
              const rect = anchor.getBoundingClientRect();
              if (!rect.width || !rect.height) {
                return null;
              }
              const timeNode = anchor.querySelector("time");
              return {
                shortcode: match[2],
                url: new URL(href, location.origin).toString(),
                post_type: match[1] === "reel" ? "video" : "image",
                published_at: timeNode?.getAttribute("datetime") || null,
              };
            }).filter(Boolean)
            """
        )

        collected: dict[str, DiscoveredPost] = {}
        for item in raw_posts:
            post = self._normalize_dom_post(item)
            if post is not None:
                collected.setdefault(post.shortcode, post)
        return list(collected.values())

    async def _collect_post_detail_from_dom(
        self,
        page: Page,
        shortcode: str,
        observed_media: dict[str, list[str]],
    ) -> CrawledPost:
        """在网络解析失败时，从页面 DOM 兜底提取帖子详情。"""

        payload = await page.evaluate(
            """
            () => {
              const article = document.querySelector("article") || document.body;
              const mediaItems = [];
              const seenKeys = new Set();
              const normalizeText = (value) => (value || "").replace(/\\s+/g, " ").trim();
              const isTranslationLabel = (value) => {
                const normalized = normalizeText(value).toLowerCase();
                if (!normalized) {
                  return false;
                }
                return [
                  "查看翻译",
                  "显示翻译",
                  "see translation",
                  "view translation",
                  "show translation",
                  "번역 보기",
                  "번역보기",
                  "ver traducción",
                  "voir la traduction",
                  "traduzione",
                  "翻訳を見る",
                ].includes(normalized);
              };
              const isRelativeTimeText = (value) => {
                const normalized = normalizeText(value).toLowerCase();
                if (!normalized) {
                  return false;
                }
                return /^\\d+\\s*(?:s|sec|secs|second|seconds|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|week|weeks|mo|month|months|y|year|years|秒|分钟|分|小时|小時|天|日|周|週|月|年|시간|분|일|주|개월|년|時間|日間|週間|か月|ヶ月|年)$/.test(normalized);
              };
              const looksLikeAvatarOrUiAsset = (value) => {
                const normalized = (value || "").toLowerCase();
                if (!normalized) {
                  return false;
                }
                return [
                  "profile_pic",
                  "profilepic",
                  "avatar",
                  "/stories/",
                  "/highlight/",
                  "s150x150",
                  "150x150",
                  "24x24",
                  "32x32",
                  "50x50",
                ].some((token) => normalized.includes(token));
              };
              const readMeta = (selector) =>
                document.querySelector(selector)?.getAttribute("content") ||
                document.querySelector(selector)?.content ||
                "";
              const html = document.documentElement.outerHTML;
              const matchedVideos = Array.from(
                html.matchAll(/https:\\/\\/[^"'\\\\\\s]+?\\.(mp4|m3u8)(?:\\?[^"'\\\\\\s]*)?/gi)
              ).map((match) => match[0]);
              const decodeJsonEscaped = (value) => {
                if (!value) {
                  return "";
                }
                try {
                  return JSON.parse(`"${value}"`);
                } catch (_error) {
                  return value;
                }
              };
              const embeddedDashManifest = decodeJsonEscaped(
                html.match(/"video_dash_manifest":"((?:\\\\.|[^"])*)"/i)?.[1] ||
                html.match(/"dash_manifest":"((?:\\\\.|[^"])*)"/i)?.[1] ||
                ""
              );
              const embeddedAudioUrl = decodeJsonEscaped(
                html.match(/"(?:audio_url|dash_audio_url|audio_download_url)":"((?:\\\\.|[^"])*)"/i)?.[1] || ""
              );
              const matchedImages = Array.from(
                html.matchAll(/https:\\/\\/[^"'\\\\\\s]+?\\.(jpg|jpeg|png|webp)(?:\\?[^"'\\\\\\s]*)?/gi)
              )
                .map((match) => match[0])
                .filter((value) => !value.includes("/emoji/"))
                .filter((value) => !looksLikeAvatarOrUiAsset(value));
              const chooseBestSource = (mediaType, values) => {
                const candidates = values.filter(Boolean).filter((value) => {
                  if (mediaType !== "image") {
                    return true;
                  }
                  return !looksLikeAvatarOrUiAsset(value);
                });
                if (!candidates.length) {
                  return "";
                }
                if (mediaType === "video") {
                  const mp4 = candidates.find((value) => /^https?:\\/\\//.test(value) && /\\.mp4(\\?|$)/i.test(value));
                  if (mp4) {
                    return mp4;
                  }
                  const videoLike = candidates.find((value) => /^https?:\\/\\//.test(value) && /(video|m3u8|mov)(\\b|\\?|$)/i.test(value));
                  if (videoLike) {
                    return videoLike;
                  }
                } else {
                  const imageLike = candidates.find((value) => /^https?:\\/\\//.test(value) && /\\.(jpg|jpeg|png|webp)(\\?|$)/i.test(value));
                  if (imageLike) {
                    return imageLike;
                  }
                }
                return (
                  candidates.find((value) => value.startsWith("http://") || value.startsWith("https://")) ||
                  candidates.find((value) => !value.startsWith("data:")) ||
                  ""
                );
              };
              const extractCaptionFromAuthorBlock = () => {
                const timeNodes = Array.from(article.querySelectorAll("time"));
                for (const timeNode of timeNodes) {
                  let current = timeNode.parentElement;
                  for (let depth = 0; current && current !== article && depth < 6; depth += 1, current = current.parentElement) {
                    const profileLink = Array.from(current.querySelectorAll('a[href^="/"]')).find((anchor) => {
                      const href = anchor.getAttribute("href") || "";
                      return /^\\/(?!p\\/|reel\\/|tv\\/|explore\\/|stories\\/|accounts\\/|direct\\/)[^/?#]+\\/?$/i.test(href);
                    });
                    if (!profileLink) {
                      continue;
                    }
                    const username = normalizeText(profileLink.textContent);
                    const textCandidates = Array.from(current.querySelectorAll("span"))
                      .map((node) => normalizeText(node.textContent))
                      .filter(Boolean);
                    const uniqueTexts = textCandidates.filter((value, index) => textCandidates.indexOf(value) === index);
                    const contentTexts = uniqueTexts.filter(
                      (value) => value !== username && !isRelativeTimeText(value) && !isTranslationLabel(value)
                    );
                    const caption = contentTexts.find((value) => value.length >= 2);
                    if (caption) {
                      return caption;
                    }
                  }
                }
                return "";
              };
              const pushMedia = (mediaType, sourceCandidates, previewCandidates) => {
                const bestSource = chooseBestSource(mediaType, sourceCandidates);
                if (!bestSource) {
                  return;
                }
                const bestPreview = chooseBestSource("image", previewCandidates || []) || bestSource;
                const dedupeKey = `${mediaType}:${bestSource}`;
                if (seenKeys.has(dedupeKey)) {
                  return;
                }
                seenKeys.add(dedupeKey);
                mediaItems.push({
                  media_type: mediaType,
                  source_url: bestSource,
                  preview_url: bestPreview,
                  audio_url: mediaType === "video" ? embeddedAudioUrl : "",
                  dash_manifest: mediaType === "video" ? embeddedDashManifest : "",
                });
              };

              const metaVideo =
                readMeta('meta[property="og:video"]') ||
                readMeta('meta[property="og:video:url"]') ||
                readMeta('meta[name="twitter:player:stream"]');
              const metaImage =
                readMeta('meta[property="og:image"]') ||
                readMeta('meta[name="twitter:image"]');

              for (const video of article.querySelectorAll("video")) {
                const sourceCandidates = [
                  video.currentSrc || "",
                  video.src || "",
                  ...Array.from(video.querySelectorAll("source")).map((source) => source.src || ""),
                  metaVideo,
                  ...matchedVideos,
                ];
                pushMedia(
                  "video",
                  sourceCandidates,
                  [
                    video.getAttribute("poster") || "",
                    metaImage,
                    ...matchedImages,
                  ]
                );
              }

              pushMedia("video", [metaVideo, ...matchedVideos], [metaImage, ...matchedImages]);

              for (const image of article.querySelectorAll("img")) {
                const src = image.currentSrc || image.src || "";
                const alt = image.getAttribute("alt") || "";
                const width = Number(image.getAttribute("width") || image.naturalWidth || 0);
                const insideHeader = Boolean(image.closest("header"));
                if (
                  !src ||
                  width < 200 ||
                  insideHeader ||
                  /profile picture|profile photo|avatar/i.test(alt) ||
                  looksLikeAvatarOrUiAsset(src)
                ) {
                  continue;
                }
                pushMedia("image", [src], [src]);
              }

              if (!mediaItems.some((item) => item.media_type === "video")) {
                pushMedia("image", [metaImage, ...matchedImages], [metaImage, ...matchedImages]);
              }

              const legacyCaptionNode =
                document.querySelector("article h1") ||
                document.querySelector("article ul li h1") ||
                document.querySelector("article ul li span") ||
                document.querySelector("main h1");
              const authorBlockCaption = extractCaptionFromAuthorBlock();
              const timeNode = document.querySelector("time");
              const canonical = document.querySelector('link[rel="canonical"]')?.href || location.href;
              const metaDescription =
                document.querySelector('meta[property="og:description"]')?.content ||
                document.querySelector('meta[name="description"]')?.content ||
                "";

              return {
                url: canonical,
                caption_candidates: [
                  normalizeText(legacyCaptionNode?.textContent || ""),
                  normalizeText(authorBlockCaption),
                ].filter(Boolean),
                meta_description: metaDescription,
                published_at: timeNode?.getAttribute("datetime") || null,
                media_items: mediaItems,
              };
            }
            """
        )

        media_items = self._normalize_media_items_from_dom(payload.get("media_items", []))
        normalized_media_items = self._replace_unfetchable_media_sources(media_items, observed_media)
        normalized_media_items = self._filter_non_content_media_items(normalized_media_items)
        return CrawledPost(
            shortcode=self._extract_shortcode(str(payload.get("url") or f"https://www.instagram.com/p/{shortcode}/")),
            url=str(payload.get("url") or f"https://www.instagram.com/p/{shortcode}/"),
            caption=(
                self._pick_richer_caption_from_object(payload.get("caption_candidates"))
                or self._extract_caption_from_meta_description(str(payload.get("meta_description") or ""))
                or None
            ),
            published_at=self._parse_datetime_like(payload.get("published_at")),
            post_type=self._infer_post_type_from_media_items(normalized_media_items),
            like_count=self._extract_like_count_from_text(str(payload.get("meta_description") or "")),
            media_items=normalized_media_items,
        )

    async def _collect_post_detail_from_page_metadata(self, page: Page, shortcode: str) -> CrawledPost | None:
        """从页面元信息与 JSON-LD 中提取一份轻量详情。

        这一路不依赖 DOM 宫格结构，主要用于补齐正文、发布时间，以及部分页面会直接暴露的
        `og:video` / `contentUrl` 等媒体地址。
        """

        payload = await page.evaluate(
            """
            () => {
              const readMeta = (selector) =>
                document.querySelector(selector)?.getAttribute("content") ||
                document.querySelector(selector)?.content ||
                "";

              return {
                url: document.querySelector('link[rel="canonical"]')?.href || location.href,
                meta_description:
                  readMeta('meta[property="og:description"]') ||
                  readMeta('meta[name="description"]'),
                og_image:
                  readMeta('meta[property="og:image"]') ||
                  readMeta('meta[name="twitter:image"]'),
                og_video:
                  readMeta('meta[property="og:video"]') ||
                  readMeta('meta[property="og:video:url"]') ||
                  readMeta('meta[name="twitter:player:stream"]'),
                published_at:
                  readMeta('meta[property="article:published_time"]') ||
                  document.querySelector("time")?.getAttribute("datetime") ||
                  "",
                ld_json_texts: Array.from(document.querySelectorAll('script[type="application/ld+json"]'))
                  .map((node) => node.textContent || "")
                  .filter(Boolean),
              };
            }
            """
        )
        if not isinstance(payload, dict):
            return None

        url = str(payload.get("url") or f"https://www.instagram.com/p/{shortcode}/")
        ld_json_summary = self._extract_ld_json_summary(payload.get("ld_json_texts"))
        caption = self._pick_richer_caption(
            [
                ld_json_summary.get("caption"),
                self._extract_caption_from_meta_description(str(payload.get("meta_description") or "")),
            ]
        )
        like_count = self._resolve_like_count_value(ld_json_summary.get("like_count")) or self._extract_like_count_from_text(
            str(payload.get("meta_description") or "")
        )
        published_at = self._parse_datetime_like(ld_json_summary.get("published_at")) or self._parse_datetime_like(
            payload.get("published_at")
        )

        media_items: list[CrawledMedia] = []
        media_sources = [
            {
                "media_type": ld_json_summary.get("media_type") or ("video" if payload.get("og_video") else "image"),
                "source_url": self._pick_first_non_empty_optional(ld_json_summary.get("source_url"), payload.get("og_video"), payload.get("og_image")),
                "preview_url": self._pick_first_non_empty_optional(ld_json_summary.get("preview_url"), payload.get("og_image")),
            }
        ]
        for position, item in enumerate(media_sources):
            source_url = str(item.get("source_url") or "").strip()
            if not source_url:
                continue
            media_type = "video" if str(item.get("media_type") or "").strip() == "video" else "image"
            media_items.append(
                CrawledMedia(
                    position=position,
                    media_type=media_type,
                    source_url=source_url,
                    audio_url=None,
                    dash_manifest=None,
                    preview_url=str(item.get("preview_url") or "").strip() or None,
                    mime_type="video/mp4" if media_type == "video" else "image/jpeg",
                )
            )

        if not media_items and not caption and published_at is None:
            return None

        return CrawledPost(
            shortcode=self._extract_shortcode(url),
            url=url,
            caption=caption,
            published_at=published_at,
            post_type=self._infer_post_type_from_media_items(media_items),
            like_count=like_count,
            media_items=media_items,
        )

    async def _prime_detail_media(self, page: Page) -> None:
        """主动触发详情页里的轮播与视频加载。

        这么做是为了让真实的媒体请求尽量在网络层出现，后续我们才能把 `blob:` 或封面图
        回填成真正的视频文件地址。

        这里会额外尝试取消静音。原因是 Instagram 某些帖子在静音状态下只拉视频轨，
        必须显式取消静音后，浏览器才会继续请求独立音轨。
        """

        await page.wait_for_timeout(1200)
        for _ in range(8):
            await page.evaluate(
                """
                () => {
                  for (const video of document.querySelectorAll("video")) {
                    video.defaultMuted = false;
                    video.muted = false;
                    video.volume = 1;
                    const playPromise = video.play?.();
                    if (playPromise && typeof playPromise.catch === "function") {
                      playPromise.catch(() => {
                        video.muted = true;
                        const retryPromise = video.play?.();
                        if (retryPromise && typeof retryPromise.catch === "function") {
                          retryPromise.catch(() => {});
                        }
                      });
                    }
                  }
                  const labels = ["Unmute", "unmute", "取消静音", "开启声音", "Tap to unmute", "Audio is muted"];
                  for (const button of Array.from(document.querySelectorAll("button"))) {
                    const combined = [
                      button.getAttribute("aria-label") || "",
                      button.textContent || "",
                      button.innerText || "",
                    ].join(" ");
                    if (labels.some((label) => combined.includes(label))) {
                      button.click();
                    }
                  }
                }
                """
            )
            await page.wait_for_timeout(900)
            moved = await page.evaluate(
                """
                () => {
                  const labels = ["Next", "next", "下一", "下一张", "Next photo", "Next slide"];
                  const buttons = Array.from(document.querySelectorAll("button"));
                  const target = buttons.find((button) => {
                    const combined = [
                      button.getAttribute("aria-label") || "",
                      button.textContent || "",
                      button.innerText || "",
                    ].join(" ");
                    return labels.some((label) => combined.includes(label));
                  });
                  if (!target) {
                    return false;
                  }
                  target.click();
                  return true;
                }
                """
            )
            if not moved:
                break
            await page.wait_for_timeout(1200)

    async def _extract_caption_from_page_metadata(self, page: Page) -> str | None:
        """从页面元信息中兜底提取正文。"""

        meta_description = await page.evaluate(
            """
            () =>
              document.querySelector('meta[property="og:description"]')?.content ||
              document.querySelector('meta[name="description"]')?.content ||
              ""
            """
        )
        return self._extract_caption_from_meta_description(str(meta_description or ""))

    async def _merge_runtime_media_entries(self, page: Page, observed_media: dict[str, list[str]]) -> dict[str, list[str]]:
        """合并页面运行期资源列表，补足响应监听可能漏掉的媒体地址。

        Instagram 的真实视频资源有时会落在 `fbcdn.net` 等 CDN 上，或者通过浏览器播放后才写入
        `performance` 资源表。这里把这部分地址一起并入，尽量让后续的视频回填更稳定。
        """

        runtime_entries = await page.evaluate(
            """
            () =>
              performance
                .getEntriesByType("resource")
                .map((entry) => ({ name: entry.name || "", initiatorType: entry.initiatorType || "" }))
            """
        )
        if not isinstance(runtime_entries, list):
            return observed_media

        merged: dict[str, list[str]] = {
            "image": list(observed_media.get("image", [])),
            "video": list(observed_media.get("video", [])),
            "audio": list(observed_media.get("audio", [])),
        }
        seen = set(merged["image"]) | set(merged["video"]) | set(merged["audio"])
        for item in runtime_entries:
            if not isinstance(item, dict):
                continue
            url = str(item.get("name") or "").strip()
            if not url or url in seen or not self._is_downloadable_url(url):
                continue
            seen.add(url)
            if self._looks_like_audio_file(url):
                merged["audio"].append(url)
            elif self._looks_like_video_file(url):
                merged["video"].append(url)
            elif self._looks_like_image_file(url):
                merged["image"].append(url)
        return merged

    async def _ensure_not_redirected_to_login(self, page: Page) -> None:
        """确保页面未被 Instagram 强制跳转到登录页。"""

        current_url = str(page.url)
        if "accounts/login" in current_url:
            raise InstagramLoginRequiredError("Instagram 当前要求先登录，抓取已暂停。")

    def _iter_candidate_objects(self, value: object) -> list[dict[str, Any]]:
        """递归遍历 JSON 树，找出所有可能代表 Instagram 帖子的字典对象。"""

        candidates: list[dict[str, Any]] = []

        def walk(node: object) -> None:
            if isinstance(node, dict):
                if self._candidate_has_media_evidence(node):
                    candidates.append(node)
                for child in node.values():
                    walk(child)
            elif isinstance(node, list):
                for child in node:
                    walk(child)

        walk(value)
        return candidates

    def _candidate_has_media_evidence(self, candidate: dict[str, Any]) -> bool:
        """判断一个字典是否足够像“帖子/媒体”对象。"""

        return bool(
            self._extract_shortcode_from_candidate(candidate)
            and (
                "media_type" in candidate
                or "thumbnail_src" in candidate
                or "display_url" in candidate
                or "image_versions2" in candidate
                or "video_versions" in candidate
                or "video_url" in candidate
                or "video_dash_manifest" in candidate
                or "edge_sidecar_to_children" in candidate
                or "carousel_media" in candidate
                or "__typename" in candidate
            )
        )

    def _normalize_candidate_to_post(self, candidate: dict[str, Any]) -> DiscoveredPost | None:
        """把 JSON 候选对象转换成帖子摘要。"""

        shortcode = self._extract_shortcode_from_candidate(candidate)
        if not shortcode:
            return None

        return DiscoveredPost(
            shortcode=shortcode,
            url=f"https://www.instagram.com/p/{shortcode}/",
            published_at=self._resolve_datetime_from_candidate(candidate),
            post_type=self._infer_post_type_from_candidate(candidate),
        )

    def _build_post_detail_from_candidates(self, candidates: list[dict[str, Any]], fallback_shortcode: str) -> CrawledPost:
        """把一组 JSON 候选对象合并成帖子详情。"""

        primary = candidates[0]
        shortcode = self._extract_shortcode_from_candidate(primary) or fallback_shortcode
        media_nodes = self._merge_media_nodes(candidates)
        media_items = [self._build_media_item_from_candidate(node, index) for index, node in enumerate(media_nodes)]

        caption = ""
        like_count: int | None = None
        published_at: datetime | None = None
        for candidate in candidates:
            if not caption:
                caption = self._resolve_caption_from_candidate(candidate) or ""
            if like_count is None:
                like_count = self._resolve_like_count_from_candidate(candidate)
            if published_at is None:
                published_at = self._resolve_datetime_from_candidate(candidate)

        return CrawledPost(
            shortcode=shortcode,
            url=f"https://www.instagram.com/p/{shortcode}/",
            caption=caption or None,
            published_at=published_at,
            post_type=self._infer_post_type_from_candidate(primary),
            like_count=like_count,
            media_items=media_items,
        )

    def _merge_post_details(
        self,
        fallback_shortcode: str,
        fallback_url: str,
        details: list[CrawledPost | None],
        observed_media: dict[str, list[str]],
    ) -> CrawledPost:
        """把网络、元信息和 DOM 三路详情合并成最终结果。

        这样做是为了避免只拿到“列表页半成品对象”时就提前返回，确保正文、发布时间和视频源
        都能从多种来源里择优补齐。
        """

        valid_details = [detail for detail in details if detail is not None]
        if not valid_details:
            return CrawledPost(
                shortcode=fallback_shortcode,
                url=fallback_url,
                caption=None,
                published_at=None,
                post_type="image",
                media_items=[],
            )

        primary = max(valid_details, key=self._score_post_detail)
        merged_media_items = self._merge_media_items([detail.media_items for detail in valid_details])
        merged_media_items = self._replace_unfetchable_media_sources(merged_media_items, observed_media)
        merged_media_items = self._filter_non_content_media_items(merged_media_items)

        caption = self._pick_richer_caption([detail.caption for detail in valid_details])
        like_count = self._pick_first_known_integer([detail.like_count for detail in valid_details])
        published_at = next((detail.published_at for detail in valid_details if detail.published_at is not None), None)
        post_type = self._infer_post_type_from_media_items(merged_media_items)
        if not merged_media_items:
            post_type = next((detail.post_type for detail in valid_details if detail.post_type), primary.post_type)

        return CrawledPost(
            shortcode=primary.shortcode or fallback_shortcode,
            url=primary.url or fallback_url,
            caption=caption,
            published_at=published_at,
            post_type=post_type,
            like_count=like_count,
            media_items=merged_media_items,
        )

    def _score_post_detail(self, detail: CrawledPost) -> int:
        """给详情结果打分，用于选择更可信的主来源。"""

        score = len(detail.media_items) * 10
        score += sum(6 for item in detail.media_items if item.media_type == "video")
        score += sum(4 for item in detail.media_items if self._looks_like_video_file(item.source_url))
        if detail.caption:
            score += min(len(detail.caption.strip()), 120) // 8
        if detail.published_at is not None:
            score += 2
        return score

    def _merge_media_items(self, media_groups: list[list[CrawledMedia]]) -> list[CrawledMedia]:
        """把多路媒体列表按位置合并为最终媒体数组。"""

        if not media_groups:
            return []

        merged: list[CrawledMedia] = []
        total_positions = max((len(items) for items in media_groups), default=0)
        for position in range(total_positions):
            position_candidates = [
                items[position]
                for items in media_groups
                if position < len(items)
            ]
            if not position_candidates:
                continue
            merged.append(self._pick_best_media_item(position_candidates, position))
        return merged

    def _pick_best_media_item(self, candidates: list[CrawledMedia], position: int) -> CrawledMedia:
        """从多个同位置媒体候选里挑出最适合下载的一项。"""

        def score(item: CrawledMedia) -> int:
            current = 0
            if item.media_type == "video":
                current += 40
            if item.audio_url:
                current += 30
            if self._looks_like_video_file(item.source_url):
                current += 80
            elif self._looks_like_image_file(item.source_url):
                current -= 15
            if item.media_type == "video":
                if item.dash_manifest:
                    preferred_video_url = self._normalize_media_url(
                        self._pick_stream_url_from_dash_manifest(item.dash_manifest, media_kind="video"),
                        "video",
                    )
                    if preferred_video_url and preferred_video_url == item.source_url:
                        current += 26
                if looks_like_instagram_dash_track(item.source_url):
                    current -= 10
                else:
                    current += 18
            if self._is_downloadable_url(item.source_url):
                current += 25
            if self._is_downloadable_url(item.preview_url or ""):
                current += 8
            if item.preview_url and item.preview_url != item.source_url:
                current += 4
            return current

        best = max(candidates, key=score)
        return CrawledMedia(
            position=position,
            media_type=best.media_type,
            source_url=best.source_url,
            audio_url=best.audio_url,
            dash_manifest=best.dash_manifest,
            preview_url=best.preview_url,
            mime_type=best.mime_type,
        )

    def _merge_media_nodes(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """从多个候选对象里挑出最完整的一组媒体节点。"""

        best_nodes: list[dict[str, Any]] = []
        best_score = -1
        for candidate in candidates:
            nodes = self._extract_media_nodes(candidate)
            score = len(nodes) * 10 + sum(1 for node in nodes if self._is_video_candidate(node)) * 3
            if score > best_score:
                best_nodes = nodes
                best_score = score
        return best_nodes or [candidates[0]]

    def _extract_media_nodes(self, candidate: dict[str, Any]) -> list[dict[str, Any]]:
        """从 JSON 候选对象中提取媒体节点列表。"""

        if "carousel_media" in candidate and isinstance(candidate["carousel_media"], list):
            nodes = [item for item in candidate["carousel_media"] if isinstance(item, dict)]
            if nodes:
                return nodes

        edge_children = candidate.get("edge_sidecar_to_children")
        if isinstance(edge_children, dict):
            edges = edge_children.get("edges")
            if isinstance(edges, list):
                nodes = [
                    edge.get("node")
                    for edge in edges
                    if isinstance(edge, dict) and isinstance(edge.get("node"), dict)
                ]
                if nodes:
                    return nodes

        return [candidate]

    def _build_media_item_from_candidate(self, candidate: dict[str, Any], position: int) -> CrawledMedia:
        """把单个 JSON 媒体节点转换成媒体项。"""

        media_type = "video" if self._is_video_candidate(candidate) else "image"
        source_url = self._normalize_media_url(
            self._pick_media_source(candidate, prefer_video=(media_type == "video")),
            media_type,
        )
        audio_url = None
        dash_manifest = None
        if media_type == "video":
            audio_url = self._normalize_media_url(self._pick_media_audio_source(candidate), "audio") or None
            dash_manifest = self._pick_media_dash_manifest(candidate)
        preview_url = self._normalize_media_url(self._pick_media_preview(candidate, fallback=source_url), "image")
        media_item = CrawledMedia(
            position=position,
            media_type=media_type,
            source_url=source_url,
            audio_url=audio_url,
            dash_manifest=dash_manifest,
            preview_url=preview_url,
            mime_type="video/mp4" if media_type == "video" else "image/jpeg",
        )
        return self._hydrate_video_media_from_dash_manifest(media_item)

    def _normalize_media_items_from_dom(self, raw_items: object) -> list[CrawledMedia]:
        """把 DOM 兜底提取出的媒体数组转换为领域对象。"""

        if not isinstance(raw_items, list):
            return []

        media_items: list[CrawledMedia] = []
        for index, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            media_type = str(item.get("media_type") or "image").strip() or "image"
            source_url = self._normalize_media_url(str(item.get("source_url") or "").strip(), media_type)
            if not source_url:
                continue
            audio_url = self._normalize_media_url(str(item.get("audio_url") or "").strip(), "audio") or None
            dash_manifest = self._pick_media_dash_manifest(item) if media_type == "video" else None
            preview_url = self._normalize_media_url(str(item.get("preview_url") or "").strip(), "image") or None
            media_items.append(
                self._hydrate_video_media_from_dash_manifest(
                    CrawledMedia(
                        position=index,
                        media_type=media_type,
                        source_url=source_url,
                        audio_url=audio_url,
                        dash_manifest=dash_manifest,
                        preview_url=preview_url,
                        mime_type="video/mp4" if media_type == "video" else "image/jpeg",
                    )
                )
            )
        return media_items

    def _normalize_observed_media_responses(self, media_responses: list[dict[str, str]]) -> dict[str, list[str]]:
        """把页面网络层观察到的媒体响应按类型分组并去重。"""

        grouped: dict[str, list[str]] = {
            "image": [],
            "video": [],
            "audio": [],
        }
        seen: set[str] = set()
        for item in media_responses:
            content_type = str(item.get("content_type", "")).strip().lower()
            if content_type.startswith("video/"):
                media_type = "video"
            elif content_type.startswith("audio/"):
                media_type = "audio"
            else:
                media_type = "image"
            url = self._normalize_media_url(str(item.get("url", "")).strip(), media_type)
            if not url or url in seen:
                continue
            seen.add(url)
            if content_type.startswith("video/"):
                grouped["video"].append(url)
            elif content_type.startswith("audio/"):
                grouped["audio"].append(url)
            elif content_type.startswith("image/"):
                grouped["image"].append(url)
        return grouped

    def _replace_unfetchable_media_sources(
        self,
        media_items: list[CrawledMedia],
        observed_media: dict[str, list[str]],
    ) -> list[CrawledMedia]:
        """把 `blob:`、封面图等不可直接用作视频源的地址替换为真实媒体地址。"""

        image_candidates = iter(observed_media.get("image", []))
        video_candidates = iter(observed_media.get("video", []))
        audio_candidates = iter(observed_media.get("audio", []))
        normalized_items: list[CrawledMedia] = []

        for item in media_items:
            source_url = item.source_url
            replacement = ""
            audio_url = item.audio_url

            if item.media_type == "video" and (
                not self._looks_like_video_file(source_url) or self._looks_like_audio_file(source_url)
            ):
                replacement = next(video_candidates, "")
            elif item.media_type == "image" and not self._is_downloadable_url(source_url):
                replacement = next(image_candidates, "")
            elif self._is_downloadable_url(source_url):
                if item.media_type == "video" and not audio_url:
                    audio_url = next(audio_candidates, "") or None
                normalized_items.append(
                    self._hydrate_video_media_from_dash_manifest(
                        CrawledMedia(
                            position=item.position,
                            media_type=item.media_type,
                            source_url=item.source_url,
                            audio_url=audio_url,
                            dash_manifest=item.dash_manifest,
                            preview_url=item.preview_url,
                            mime_type=item.mime_type,
                        )
                    )
                )
                continue

            if not replacement:
                replacement = item.preview_url if self._is_downloadable_url(item.preview_url or "") else ""
            if item.media_type == "video" and not audio_url:
                fallback_audio = next(audio_candidates, "")
                if fallback_audio and fallback_audio not in {replacement, source_url}:
                    audio_url = fallback_audio

            normalized_items.append(
                self._hydrate_video_media_from_dash_manifest(
                    CrawledMedia(
                        position=item.position,
                        media_type=item.media_type,
                        source_url=replacement or source_url,
                        audio_url=audio_url,
                        dash_manifest=item.dash_manifest,
                        preview_url=item.preview_url,
                        mime_type=item.mime_type,
                    )
                )
            )

        return self._collapse_video_variants(normalized_items)

    def _hydrate_video_media_from_dash_manifest(self, item: CrawledMedia) -> CrawledMedia:
        """用 DASH manifest 补齐视频项的最佳视频轨和独立音轨地址。

        DOM 兜底场景经常只拿到“某一个码率的视频 URL + 整份 MPD 文本”。如果后续继续
        直接使用这个原始 URL，同一条 Reel 可能会被展开成多个码率变体，甚至完全拿不到
        `audio_url`。这里统一把 MPD 当成权威来源：
        1. 优先从 MPD 里挑出最佳视频轨，避免保留随机命中的低码率或错误轨道；
        2. 在详情本身没给 `audio_url` 时，从 MPD 中补齐可直接下载的音轨地址。
        """

        if item.media_type != "video" or not item.dash_manifest:
            return item

        preferred_video_url = self._normalize_media_url(
            self._pick_stream_url_from_dash_manifest(item.dash_manifest, media_kind="video"),
            "video",
        )
        preferred_audio_url = self._normalize_media_url(
            self._pick_stream_url_from_dash_manifest(item.dash_manifest, media_kind="audio"),
            "audio",
        ) or None

        source_url = item.source_url
        if preferred_video_url and (
            not self._looks_like_video_file(source_url)
            or self._looks_like_audio_file(source_url)
            or looks_like_instagram_dash_track(source_url)
        ):
            source_url = preferred_video_url

        return CrawledMedia(
            position=item.position,
            media_type=item.media_type,
            source_url=source_url,
            audio_url=item.audio_url or preferred_audio_url,
            dash_manifest=item.dash_manifest,
            preview_url=item.preview_url,
            mime_type=item.mime_type,
        )

    def _collapse_video_variants(self, media_items: list[CrawledMedia]) -> list[CrawledMedia]:
        """按资产标识折叠同一条视频的多码率变体。

        Instagram 在 DOM 和运行时响应里经常同时暴露同一视频的多个码率版本。
        如果不在这里收口，单条 Reel 会被误判成轮播，后续同步也会尝试下载多份
        实际上属于同一资产的文件。这里优先按 DASH manifest 和 `xpv_asset_id`
        归并，只保留每组里最适合下载的一项。
        """

        if len(media_items) <= 1:
            return media_items

        grouped_items: dict[str, list[CrawledMedia]] = {}

        for item in media_items:
            key = self._build_video_variant_group_key(item)
            if not key:
                continue
            if key not in grouped_items:
                grouped_items[key] = []
            grouped_items[key].append(item)

        if not grouped_items:
            return media_items

        collapsed_items: list[CrawledMedia] = []
        used_keys: set[str] = set()
        for item in media_items:
            key = self._build_video_variant_group_key(item)
            if not key:
                collapsed_items.append(item)
                continue
            if key in used_keys:
                continue
            used_keys.add(key)
            collapsed_items.append(self._pick_best_media_item(grouped_items[key], position=len(collapsed_items)))

        return [
            CrawledMedia(
                position=index,
                media_type=item.media_type,
                source_url=item.source_url,
                audio_url=item.audio_url,
                dash_manifest=item.dash_manifest,
                preview_url=item.preview_url,
                mime_type=item.mime_type,
            )
            for index, item in enumerate(collapsed_items)
        ]

    def _build_video_variant_group_key(self, item: CrawledMedia) -> str:
        """为视频媒体项生成“同一资产变体”的分组键。"""

        if item.media_type != "video":
            return ""
        if item.dash_manifest:
            return f"manifest:{item.dash_manifest}"

        metadata = extract_instagram_urlgen_metadata(item.source_url)
        asset_id = metadata.get("xpv_asset_id") or metadata.get("xpv_asset")
        if asset_id:
            return f"xpv:{asset_id}"
        return ""

    def _filter_non_content_media_items(self, media_items: list[CrawledMedia]) -> list[CrawledMedia]:
        """过滤头像、界面装饰图等非正文媒体。

        对视频帖子来说，我们只需要下载视频本体；封面保留在 `preview_url` 即可，
        不应再把额外图片当成独立媒体项下载。
        """

        if not media_items:
            return []

        has_video = any(item.media_type == "video" for item in media_items)
        filtered_items: list[CrawledMedia] = []

        for item in media_items:
            if item.media_type == "image":
                if self._looks_like_avatar_or_ui_asset(item.source_url) or self._looks_like_avatar_or_ui_asset(item.preview_url or ""):
                    continue
                if has_video:
                    continue
            filtered_items.append(item)

        if filtered_items:
            return [
                CrawledMedia(
                    position=index,
                    media_type=item.media_type,
                    source_url=item.source_url,
                    audio_url=item.audio_url,
                    dash_manifest=item.dash_manifest,
                    preview_url=item.preview_url,
                    mime_type=item.mime_type,
                )
                for index, item in enumerate(filtered_items)
            ]
        return media_items

    def _normalize_dom_post(self, payload: object) -> DiscoveredPost | None:
        """把 DOM 兜底提取出的原始对象转换为帖子摘要。"""

        if not isinstance(payload, dict):
            return None
        shortcode = str(payload.get("shortcode") or "").strip()
        url = str(payload.get("url") or "").strip()
        if not shortcode or not url:
            return None
        return DiscoveredPost(
            shortcode=shortcode,
            url=url,
            published_at=self._parse_datetime_like(payload.get("published_at")),
            post_type=str(payload.get("post_type") or "image"),
        )

    def _extract_shortcode_from_candidate(self, candidate: dict[str, Any]) -> str:
        """从 JSON 候选对象中提取 shortcode。

        Instagram 某些详情响应不会直接给 `shortcode`，而是只给 `permalink`
        或其它 URL 字段。这里统一从这些 URL 里补提，避免因为字段名变化导致
        网络详情整条漏掉。
        """

        for field_name in ("shortcode", "code"):
            value = candidate.get(field_name)
            if value:
                return str(value).strip()
        for field_name in ("url", "permalink", "permalink_url", "link", "canonical_url"):
            value = str(candidate.get(field_name) or "").strip()
            if value and "instagram.com" in value:
                shortcode = self._extract_shortcode(value)
                if shortcode:
                    return shortcode
        return ""

    def _resolve_caption_from_candidate(self, candidate: object) -> str | None:
        """从 JSON 候选对象中提取正文。"""

        if isinstance(candidate, list):
            for item in candidate:
                text = self._resolve_caption_from_candidate(item)
                if text:
                    return text
            return None
        if not isinstance(candidate, dict):
            return None

        for field_name in ("caption_text", "caption", "description", "text"):
            value = candidate.get(field_name)
            text = self._extract_text_from_caption_value(value)
            if text:
                return text

        edge_caption = candidate.get("edge_media_to_caption")
        if isinstance(edge_caption, dict):
            edges = edge_caption.get("edges")
            if isinstance(edges, list):
                for edge in edges:
                    if not isinstance(edge, dict):
                        continue
                    node = edge.get("node")
                    if isinstance(node, dict):
                        text = str(node.get("text", "")).strip()
                        if text:
                            return text

        for field_name in ("accessibility_caption",):
            value = str(candidate.get(field_name, "")).strip()
            if value:
                return value

        for nested_key in (
            "sharing_friction_info",
            "clip_metadata",
            "caption_info",
            "media_overlay_info",
            "text_post_app_info",
            "title",
            "node",
        ):
            nested_value = candidate.get(nested_key)
            if isinstance(nested_value, (dict, list)):
                text = self._resolve_caption_from_candidate(nested_value)
                if text:
                    return text
        return None

    def _resolve_datetime_from_candidate(self, candidate: dict[str, Any]) -> datetime | None:
        """从 JSON 候选对象中提取发布时间。"""

        for field_name in ("taken_at", "taken_at_timestamp", "date"):
            value = candidate.get(field_name)
            parsed = self._parse_datetime_like(value)
            if parsed is not None:
                return parsed
        return None

    def _resolve_like_count_from_candidate(self, candidate: object) -> int | None:
        """从 JSON 候选对象中提取点赞数。"""

        if isinstance(candidate, list):
            for item in candidate:
                like_count = self._resolve_like_count_from_candidate(item)
                if like_count is not None:
                    return like_count
            return None
        if not isinstance(candidate, dict):
            return None

        for field_name in ("like_count", "likes", "favorite_count"):
            like_count = self._resolve_like_count_value(candidate.get(field_name))
            if like_count is not None:
                return like_count

        for nested_key in ("edge_media_preview_like", "edge_liked_by", "likers"):
            nested_value = candidate.get(nested_key)
            if isinstance(nested_value, dict):
                like_count = self._resolve_like_count_value(nested_value.get("count"))
                if like_count is not None:
                    return like_count

        for nested_key in ("node", "social_context", "sharing_friction_info"):
            nested_value = candidate.get(nested_key)
            if isinstance(nested_value, (dict, list)):
                like_count = self._resolve_like_count_from_candidate(nested_value)
                if like_count is not None:
                    return like_count
        return None

    def _infer_post_type_from_candidate(self, candidate: dict[str, Any]) -> str:
        """根据 JSON 候选对象推断帖子类型。"""

        typename = str(candidate.get("__typename", "") or "").lower()
        product_type = str(candidate.get("product_type", "") or "").lower()
        media_type = candidate.get("media_type")
        media_nodes = self._extract_media_nodes(candidate)

        if len(media_nodes) > 1:
            return "carousel"
        if "sidecar" in typename or int(media_type or 0) == 8:
            return "carousel"
        if self._is_video_candidate(candidate) or "video" in typename or "clips" in product_type or "reel" in product_type:
            return "video"
        return "image"

    def _infer_post_type_from_media_items(self, media_items: list[CrawledMedia]) -> str:
        """根据媒体列表推断帖子类型。"""

        if len(media_items) > 1:
            return "carousel"
        if any(item.media_type == "video" for item in media_items):
            return "video"
        return "image"

    def _is_video_candidate(self, candidate: dict[str, Any]) -> bool:
        """判断 JSON 媒体节点是否为视频。"""

        return bool(
            candidate.get("is_video")
            or candidate.get("video_url")
            or candidate.get("video_versions")
            or int(candidate.get("media_type") or 0) == 2
        )

    def _pick_media_source(self, candidate: dict[str, Any], prefer_video: bool) -> str:
        """从 JSON 媒体节点中选择最适合下载的原始地址。"""

        values: list[object] = []
        if prefer_video:
            values.extend(
                [
                    candidate.get("video_url"),
                    candidate.get("progressive_download_url"),
                    candidate.get("video_download_url"),
                    candidate.get("playback_url"),
                    candidate.get("contentUrl"),
                    candidate.get("content_url"),
                    self._pick_first_candidate_url_from_nested_collection(candidate.get("video_versions"), media_kind="video"),
                    self._pick_media_stream_url_from_dash_manifests(candidate, media_kind="video"),
                ]
            )
        values.extend(
            [
                candidate.get("src"),
                candidate.get("display_url"),
                candidate.get("thumbnail_src"),
                candidate.get("thumbnail_url"),
                self._pick_first_candidate_url_from_nested_collection(candidate.get("display_resources")),
                self._pick_first_candidate_url_from_image_versions(candidate.get("image_versions2")),
            ]
        )
        return self._pick_first_non_empty(*values)

    def _pick_media_audio_source(self, candidate: dict[str, Any]) -> str:
        """从 JSON 媒体节点中提取可用于合成视频的独立音轨地址。

        Instagram 视频详情并不总会直接给出“带音频的整段 MP4”，
        某些帖子只返回 DASH 单独视频轨。这里会优先读取显式音频字段，
        不存在时再回退解析 DASH manifest，尽量把可复用的音轨补出来。
        """

        return self._pick_first_non_empty_optional(
            candidate.get("audio_url"),
            candidate.get("audio_download_url"),
            candidate.get("dash_audio_url"),
            self._pick_first_candidate_url_from_nested_collection(candidate.get("audio_versions"), media_kind="audio"),
            self._pick_first_candidate_url_from_nested_collection(candidate.get("audio"), media_kind="audio"),
            self._pick_first_candidate_url_from_nested_collection(candidate.get("audio_tracks"), media_kind="audio"),
            self._pick_media_stream_url_from_dash_manifests(candidate, media_kind="audio"),
        )

    def _pick_media_dash_manifest(self, candidate: dict[str, Any]) -> str | None:
        """提取当前媒体节点携带的首个可用 DASH manifest 文本。

        当 Instagram 只提供分片清单时，单独提取一个“视频 URL”或“音频 URL”
        并不总能得到完整可播放文件。保留原始 MPD 后，后续同步阶段可以直接把
        清单交给 `ffmpeg` 的 DASH demuxer 处理，稳定性通常更高。
        """

        for manifest in self._extract_dash_manifests(candidate):
            normalized_manifest = normalize_dash_manifest(manifest)
            if "<mpd" in normalized_manifest.lower():
                return normalized_manifest
        return None

    def _pick_media_preview(self, candidate: dict[str, Any], fallback: str) -> str:
        """从 JSON 媒体节点中选择预览地址。"""

        return self._pick_first_non_empty(
            candidate.get("thumbnail_src"),
            candidate.get("thumbnail_url"),
            candidate.get("display_url"),
            self._pick_first_candidate_url_from_nested_collection(candidate.get("display_resources")),
            self._pick_first_candidate_url_from_image_versions(candidate.get("image_versions2")),
            fallback,
        )

    def _pick_first_candidate_url_from_nested_collection(self, value: object, media_kind: str = "image") -> str:
        """从列表或嵌套字典结构里提取最合适的候选 URL。

        Args:
            value: Instagram 返回的候选数组或嵌套结构。
            media_kind: 当前需要提取的媒体类型，可选 `image`、`video`、`audio`。
        """

        direct = self._pick_first_candidate_url(value, media_kind=media_kind)
        if direct:
            return direct
        if isinstance(value, dict):
            for key in ("candidates", "versions", "items"):
                nested = self._pick_first_candidate_url(value.get(key), media_kind=media_kind)
                if nested:
                    return nested
            for nested_value in value.values():
                nested = self._pick_first_candidate_url(nested_value, media_kind=media_kind)
                if nested:
                    return nested
        return ""

    def _pick_first_candidate_url(self, value: object, media_kind: str = "image") -> str:
        """从候选数组中提取更合适的可用 URL。

        图片场景继续优先选择更高分辨率的资源；视频和音频场景则额外考虑
        是否像 DASH 单轨、是否显式声明带音轨，以及候选自带的带宽信息。
        """

        if not isinstance(value, list):
            return ""
        ranked_items = sorted(
            [item for item in value if isinstance(item, dict)],
            key=lambda item: self._score_candidate_url_item(item, media_kind),
            reverse=True,
        )
        for item in ranked_items:
            url = str(item.get("url", "")).strip()
            if url:
                return url
        return ""

    def _score_candidate_url_item(self, item: dict[str, Any], media_kind: str) -> tuple[int, int, int, int]:
        """给媒体候选 URL 打分。

        之所以不再只按宽度排序，是因为 Instagram 常把 DASH 单独视频轨也放在
        `video_versions` 里。如果只挑“最大尺寸”，很容易稳定命中无音轨资源。
        """

        url = str(item.get("url", "")).strip()
        if not url:
            return (-1, -1, -1, -1)

        width = int(item.get("width") or 0)
        height = int(item.get("height") or 0)
        bitrate = int(item.get("bitrate") or item.get("average_bitrate") or item.get("bandwidth") or 0)

        if media_kind == "video":
            has_audio_hint = bool(item.get("has_audio") or item.get("audio_codec") or item.get("audio_bitrate"))
            dash_penalty = 1 if looks_like_instagram_dash_track(url) else 0
            return (
                1 if has_audio_hint else 0,
                -dash_penalty,
                bitrate,
                width * height,
            )

        if media_kind == "audio":
            return (
                bitrate,
                int(item.get("audio_bitrate") or 0),
                width,
                height,
            )

        return (
            width * height,
            height,
            width,
            bitrate,
        )

    def _pick_first_candidate_url_from_image_versions(self, value: object) -> str:
        """从 `image_versions2` 结构中提取第一个可用 URL。"""

        if not isinstance(value, dict):
            return ""
        candidates = value.get("candidates")
        return self._pick_first_candidate_url(candidates)

    def _pick_media_stream_url_from_dash_manifests(self, candidate: dict[str, Any], media_kind: str) -> str:
        """从候选对象携带的 DASH manifest 中提取指定媒体流地址。

        Instagram 某些帖子只会在 `video_dash_manifest` 一类字段里暴露音轨。
        这里统一遍历候选对象中的 MPD 文本，再挑出最适合下载的音频或视频流。
        """

        for manifest in self._extract_dash_manifests(candidate):
            stream_url = self._pick_stream_url_from_dash_manifest(manifest, media_kind=media_kind)
            if stream_url:
                return stream_url
        return ""

    def _extract_dash_manifests(self, value: object) -> list[str]:
        """递归收集候选对象中出现的 DASH manifest 文本。"""

        manifests: list[str] = []

        def walk(node: object, depth: int = 0) -> None:
            if depth > 8:
                return
            if isinstance(node, str):
                if "<mpd" in node.lower():
                    manifests.append(node)
                return
            if isinstance(node, dict):
                for child in node.values():
                    walk(child, depth + 1)
                return
            if isinstance(node, list):
                for child in node:
                    walk(child, depth + 1)

        walk(value)
        return manifests

    def _pick_stream_url_from_dash_manifest(self, manifest: str, media_kind: str) -> str:
        """从 DASH MPD 文本里选出指定媒体类型的最佳 BaseURL。

        Instagram 的 MPD 结构并不总是稳定：
        1. 有时 `mimeType` / `contentType` 只写在 `Representation` 上；
        2. 有时根节点、`Period`、`AdaptationSet` 和 `Representation` 会分别提供
           相对 `BaseURL` 片段，需要按层级拼成最终可下载地址。

        这里显式遍历层级节点并组合 URL，避免因为只看 `AdaptationSet` 或只读单层
        `BaseURL` 而漏掉独立音轨。
        """

        normalized_manifest = normalize_dash_manifest(manifest)
        if "<mpd" not in normalized_manifest.lower():
            return ""

        try:
            root = ET.fromstring(normalized_manifest)
        except ET.ParseError:
            return ""

        namespace = ""
        if root.tag.startswith("{") and "}" in root.tag:
            namespace = root.tag[1 : root.tag.index("}")]

        def with_namespace(tag_name: str) -> str:
            return f"{{{namespace}}}{tag_name}" if namespace else tag_name

        best_url = ""
        best_score = -1
        root_base_url = self._extract_dash_direct_base_url(root, namespace)
        periods = root.findall(with_namespace("Period")) or [root]

        for period in periods:
            period_base_url = self._join_dash_base_urls(
                root_base_url,
                self._extract_dash_direct_base_url(period, namespace),
            )
            adaptation_sets = period.findall(with_namespace("AdaptationSet"))
            if not adaptation_sets and period is root:
                adaptation_sets = root.findall(f".//{with_namespace('AdaptationSet')}")

            for adaptation_set in adaptation_sets:
                adaptation_base_url = self._join_dash_base_urls(
                    period_base_url,
                    self._extract_dash_direct_base_url(adaptation_set, namespace),
                )
                representations = adaptation_set.findall(with_namespace("Representation")) or [adaptation_set]
                for representation in representations:
                    if not self._dash_stream_matches_kind(adaptation_set, representation, media_kind):
                        continue

                    base_url = self._join_dash_base_urls(
                        adaptation_base_url,
                        self._extract_dash_direct_base_url(representation, namespace),
                    )
                    if not base_url:
                        continue

                    score = int(representation.attrib.get("bandwidth") or adaptation_set.attrib.get("bandwidth") or 0)
                    if media_kind == "video":
                        score += int(representation.attrib.get("width") or 0) * int(representation.attrib.get("height") or 0)
                    if score > best_score:
                        best_score = score
                        best_url = base_url

        return best_url

    def _dash_stream_matches_kind(
        self,
        adaptation_set: ET.Element,
        representation: ET.Element,
        media_kind: str,
    ) -> bool:
        """判断 DASH 流节点是否属于目标媒体类型。

        Instagram 有时会把 `mimeType` 只放在 `Representation` 上，因此这里需要
        同时查看 `AdaptationSet` 与 `Representation`，并在字段缺失时根据 codec 做兜底。
        """

        content_type = self._pick_first_non_empty_optional(
            representation.attrib.get("contentType"),
            adaptation_set.attrib.get("contentType"),
        ).lower()
        mime_type = self._pick_first_non_empty_optional(
            representation.attrib.get("mimeType"),
            adaptation_set.attrib.get("mimeType"),
        ).lower()
        codecs = self._pick_first_non_empty_optional(
            representation.attrib.get("codecs"),
            adaptation_set.attrib.get("codecs"),
        ).lower()

        if media_kind == "audio":
            return (
                content_type == "audio"
                or mime_type.startswith("audio/")
                or codecs.startswith(("mp4a", "aac", "opus", "vorbis", "ac-3", "ec-3"))
            )
        if media_kind == "video":
            return (
                content_type == "video"
                or mime_type.startswith("video/")
                or codecs.startswith(("avc", "h264", "hev", "hvc", "vp8", "vp9", "av01"))
            )
        return False

    def _extract_dash_direct_base_url(self, element: ET.Element, namespace: str) -> str:
        """读取 DASH 节点自身直接声明的 `BaseURL`。"""

        def with_namespace(tag_name: str) -> str:
            return f"{{{namespace}}}{tag_name}" if namespace else tag_name

        base_url = element.find(with_namespace("BaseURL"))
        if base_url is not None and (base_url.text or "").strip():
            return html.unescape(str(base_url.text or "").strip())
        return ""

    def _join_dash_base_urls(self, *parts: str) -> str:
        """按 DASH 层级拼接 `BaseURL` 片段。

        MPD 允许根节点、`Period`、`AdaptationSet`、`Representation` 各自声明
        绝对或相对 `BaseURL`。这里按出现顺序逐层拼接，确保最终返回的地址是
        可直接下载的完整 URL。
        """

        joined = ""
        for part in parts:
            normalized = str(part or "").strip()
            if not normalized:
                continue
            joined = normalized if not joined else urljoin(joined, normalized)
        return joined

    def _pick_first_non_empty(self, *values: object) -> str:
        """从一组候选值中返回第一个非空字符串。"""

        for value in values:
            normalized = self._coerce_scalar_text(value)
            if normalized:
                return normalized
        raise ValueError("Instagram 页面响应未返回可用媒体地址。")

    def _pick_first_non_empty_optional(self, *values: object) -> str:
        """从一组候选值中返回第一个非空字符串，不存在时返回空串。"""

        for value in values:
            normalized = self._coerce_scalar_text(value)
            if normalized:
                return normalized
        return ""

    def _is_downloadable_url(self, value: str) -> bool:
        """判断一个地址是否可以直接交给 `httpx` 下载。"""

        return value.startswith("http://") or value.startswith("https://")

    def _normalize_media_url(self, value: str, media_type: str) -> str:
        """把媒体地址整理成更适合落库和下载的形式。"""

        normalized = value.strip()
        if not normalized:
            return ""
        if media_type == "video" and self._looks_like_partial_media_url(normalized):
            parts = urlsplit(normalized)
            filtered_query = [
                (key, item_value)
                for key, item_value in parse_qsl(parts.query, keep_blank_values=True)
                if key.lower() not in {"bytestart", "byteend"}
            ]
            normalized = urlunsplit(
                (
                    parts.scheme,
                    parts.netloc,
                    parts.path,
                    urlencode(filtered_query, doseq=True),
                    parts.fragment,
                )
            )
        return normalized

    def _looks_like_partial_media_url(self, value: str) -> bool:
        """判断一个视频地址是否像分段范围请求。"""

        normalized = value.lower()
        if not self._is_downloadable_url(normalized):
            return False
        return "bytestart=" in normalized or "byteend=" in normalized

    def _looks_like_video_file(self, value: str) -> bool:
        """判断一个地址是否更像真实视频文件而不是封面图。"""

        normalized = value.lower()
        if not self._is_downloadable_url(normalized):
            return False
        if self._looks_like_audio_file(normalized):
            return False
        if ".mp4" in normalized or ".mov" in normalized:
            return True
        return "video" in normalized and not any(image_marker in normalized for image_marker in (".jpg", ".jpeg", ".png", ".webp"))

    def _looks_like_audio_file(self, value: str) -> bool:
        """判断一个地址是否更像独立音轨资源。

        之所以需要这层判断，是因为 Instagram 的音轨有时同样放在 MP4 容器里。
        如果只看文件后缀，容易把“只有声音没有画面”的资源误判成视频。
        """

        normalized = value.lower()
        if not self._is_downloadable_url(normalized):
            return False
        return any(marker in normalized for marker in (".m4a", ".mp3", ".aac", ".ogg", ".wav", "audio/"))

    def _looks_like_image_file(self, value: str) -> bool:
        """判断一个地址是否更像图片资源。"""

        normalized = value.lower()
        if not self._is_downloadable_url(normalized):
            return False
        return any(marker in normalized for marker in (".jpg", ".jpeg", ".png", ".webp", ".gif", "image"))

    def _looks_like_avatar_or_ui_asset(self, value: str) -> bool:
        """判断一个图片地址是否更像头像或界面装饰图。"""

        normalized = value.lower()
        if not normalized:
            return False
        return any(
            marker in normalized
            for marker in (
                "profile_pic",
                "profilepic",
                "avatar",
                "/stories/",
                "/highlight/",
                "s150x150",
                "150x150",
                "24x24",
                "32x32",
                "50x50",
            )
        )

    def _extract_caption_from_meta_description(self, value: str) -> str | None:
        """从 `og:description` / `description` 文本中拆出正文。"""

        normalized = value.strip()
        if not normalized:
            return None
        if normalized.count('"') >= 2:
            quoted = normalized.split('"')
            for fragment in reversed(quoted):
                candidate = fragment.strip()
                if candidate:
                    return self._normalize_caption_text(candidate) or None
        if ":" in normalized:
            candidate = normalized.rsplit(":", 1)[-1].strip().strip('"')
            if candidate:
                return self._normalize_caption_text(candidate) or None
        return self._normalize_caption_text(normalized) or None

    def _pick_richer_caption(self, values: list[str | None]) -> str | None:
        """从多路正文候选里挑选信息量更高的一条。"""

        normalized_values = [self._normalize_caption_text(value) for value in values]
        normalized_values = [value for value in normalized_values if value]
        if not normalized_values:
            return None
        return max(normalized_values, key=len)

    def _pick_richer_caption_from_object(self, values: object) -> str | None:
        """从未知结构中提取多条正文候选，并挑出信息量最高的一条。"""

        if isinstance(values, list):
            return self._pick_richer_caption([str(value or "") for value in values])
        return self._normalize_caption_text(values) or None

    def _normalize_caption_text(self, value: object) -> str:
        """清洗正文候选，去掉翻译按钮、时间文案和无信息占位符。

        Instagram 详情页现在经常把“用户名 + 时间 + 正文 + 查看翻译”渲染在同一个块里。
        如果不做收敛，抓取器很容易把 `查看翻译`、`.` 之类的占位文本误当正文写入数据库。
        """

        text = re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()
        if not text:
            return ""
        if text.lower() in {
            "查看翻译",
            "显示翻译",
            "see translation",
            "view translation",
            "show translation",
            "번역 보기",
            "번역보기",
            "ver traducción",
            "voir la traduction",
            "翻訳を見る",
        }:
            return ""
        if re.fullmatch(
            r"\d+\s*(?:s|sec|secs|second|seconds|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|week|weeks|mo|month|months|y|year|years|秒|分钟|分|小时|小時|天|日|周|週|月|年|시간|분|일|주|개월|년|時間|日間|週間|か月|ヶ月|年)",
            text.lower(),
        ):
            return ""
        if not re.search(r"[\w\u00C0-\u024F\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", text):
            return ""
        return text

    def _pick_first_known_integer(self, values: list[int | None]) -> int | None:
        """从一组整数候选中取第一个有效值。"""

        for value in values:
            if isinstance(value, int):
                return value
        return None

    def _extract_text_from_caption_value(self, value: object) -> str | None:
        """从各种 caption 形态里提取纯文本正文。"""

        if isinstance(value, str):
            return value.strip() or None
        if isinstance(value, dict):
            for nested_key in ("text", "content", "plain_text", "description", "caption"):
                nested_text = self._extract_text_from_caption_value(value.get(nested_key))
                if nested_text:
                    return nested_text
        if isinstance(value, list):
            for item in value:
                nested_text = self._extract_text_from_caption_value(item)
                if nested_text:
                    return nested_text
        return None

    def _coerce_scalar_text(self, value: object) -> str:
        """把标量、列表或字典值尽量收敛成第一个可用字符串。

        这个辅助方法主要服务于 JSON-LD 和 Instagram 返回的嵌套字段，
        避免把整个列表/字典直接转成 Python 字符串表示写入结果。
        """

        if isinstance(value, str):
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value).strip()
        if isinstance(value, dict):
            for nested_key in (
                "url",
                "contentUrl",
                "content_url",
                "thumbnailUrl",
                "thumbnail_url",
                "image",
                "text",
                "description",
                "caption",
                "content",
                "plain_text",
            ):
                normalized = self._coerce_scalar_text(value.get(nested_key))
                if normalized:
                    return normalized
            for nested_value in value.values():
                normalized = self._coerce_scalar_text(nested_value)
                if normalized:
                    return normalized
            return ""
        if isinstance(value, list):
            for item in value:
                normalized = self._coerce_scalar_text(item)
                if normalized:
                    return normalized
        return ""

    def _extract_ld_json_summary(self, raw_texts: object) -> dict[str, object]:
        """从页面 JSON-LD 中提取正文、发布时间和首个媒体地址。"""

        summary: dict[str, object] = {
            "caption": "",
            "published_at": "",
            "source_url": "",
            "preview_url": "",
            "media_type": "",
            "like_count": None,
        }
        if not isinstance(raw_texts, list):
            return summary

        def walk(node: object) -> list[dict[str, Any]]:
            collected: list[dict[str, Any]] = []
            if isinstance(node, dict):
                collected.append(node)
                for child in node.values():
                    collected.extend(walk(child))
            elif isinstance(node, list):
                for child in node:
                    collected.extend(walk(child))
            return collected

        nodes: list[dict[str, Any]] = []
        for raw_text in raw_texts:
            if not isinstance(raw_text, str) or not raw_text.strip():
                continue
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                continue
            nodes.extend(walk(parsed))

        for node in nodes:
            if not summary["caption"]:
                summary["caption"] = self._pick_first_non_empty_optional(
                    node.get("caption"),
                    node.get("description"),
                    node.get("articleBody"),
                )
            if not summary["published_at"]:
                summary["published_at"] = self._pick_first_non_empty_optional(
                    node.get("uploadDate"),
                    node.get("datePublished"),
                )
            if summary["like_count"] is None:
                summary["like_count"] = self._resolve_like_count_value(
                    node.get("userInteractionCount")
                    or node.get("interactionCount")
                    or (
                        node.get("interactionStatistic", {}).get("userInteractionCount")
                        if isinstance(node.get("interactionStatistic"), dict)
                        else None
                    )
                )

            media_type = str(node.get("@type") or "").lower()
            if "video" in media_type and not summary["source_url"]:
                summary["source_url"] = self._pick_first_non_empty_optional(
                    node.get("contentUrl"),
                    node.get("contentURL"),
                    node.get("embedUrl"),
                    node.get("url"),
                )
                summary["preview_url"] = self._pick_first_non_empty_optional(
                    node.get("thumbnailUrl"),
                    node.get("image"),
                )
                summary["media_type"] = "video"
            elif not summary["source_url"]:
                summary["source_url"] = self._pick_first_non_empty_optional(
                    node.get("image"),
                    node.get("thumbnailUrl"),
                    node.get("url"),
                )
                summary["preview_url"] = self._pick_first_non_empty_optional(
                    node.get("thumbnailUrl"),
                    node.get("image"),
                )
                summary["media_type"] = "image"

        return summary

    def _resolve_like_count_value(self, value: object) -> int | None:
        """把各种点赞数字段统一转换成整数。"""

        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value >= 0 else None
        if isinstance(value, float):
            return int(value) if value >= 0 else None
        if isinstance(value, str):
            digits = "".join(char for char in value if char.isdigit())
            if digits:
                return int(digits)
        return None

    def _extract_like_count_from_text(self, value: str) -> int | None:
        """从页面描述文本中提取点赞数。"""

        normalized = value.strip()
        if not normalized:
            return None

        import re

        patterns = [
            r"([\d,\.]+)\s+likes?\b",
            r"([\d,\.]+)\s*次赞",
            r"([\d,\.]+)\s*个赞",
            r"赞[:：]?\s*([\d,\.]+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, normalized, flags=re.IGNORECASE)
            if not match:
                continue
            digits = "".join(char for char in match.group(1) if char.isdigit())
            if digits:
                return int(digits)
        return None

    def _parse_datetime_like(self, value: object) -> datetime | None:
        """把常见的 Instagram 时间字段转换成 `datetime`。"""

        if isinstance(value, datetime):
            return value
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        raw_value = str(value or "").strip()
        if not raw_value:
            return None
        try:
            return datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
        except ValueError:
            return None

    def _extract_shortcode(self, url: str) -> str:
        """从帖子 URL 中提取 shortcode。

        真实链接可能带 query、fragment，或者包含用户名前缀路径。
        这里优先按 Instagram 常见路由片段解析，避免把 `?foo=bar`
        一并误当成 shortcode，导致详情候选匹配失败。
        """

        parsed = urlsplit(str(url or "").strip())
        path_parts = [part for part in parsed.path.split("/") if part]
        for index, part in enumerate(path_parts):
            if part in {"p", "reel", "reels", "tv"} and index + 1 < len(path_parts):
                return path_parts[index + 1].strip()
        return path_parts[-1].strip() if path_parts else ""
