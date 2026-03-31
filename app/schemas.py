"""FastAPI 接口与页面所需的数据结构。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class AccountCreate(BaseModel):
    """创建或更新抓取账号时使用的请求体。"""

    username: str = Field(min_length=1, max_length=255)
    mode: str = Field(default="session")


class BrowserSessionRead(BaseModel):
    """返回给前端的浏览器会话状态。"""

    browser_ready: bool
    logged_in: bool
    startup_error: str
    login_url: str
    workspace_url: str


class AccountRead(BaseModel):
    """账号摘要信息。"""

    id: int
    username: str
    mode: str
    status: str
    last_error: str | None
    last_crawled_at: datetime | None

    class Config:
        from_attributes = True


class MediaRead(BaseModel):
    """媒体项的只读结构。"""

    id: int
    position: int
    media_type: str
    source_url: str
    preview_url: str | None
    object_key: str | None
    mime_type: str | None
    upload_status: str
    file_size: int | None

    class Config:
        from_attributes = True


class PostRead(BaseModel):
    """帖子详情结构。"""

    id: int
    shortcode: str
    url: str
    caption: str | None
    like_count: int | None
    storage_url: str | None
    cover_url: str | None
    video_url: str | None
    published_at: datetime | None
    post_type: str
    media_count: int
    crawl_status: str
    last_error: str | None
    media_items: list[MediaRead]

    class Config:
        from_attributes = True
