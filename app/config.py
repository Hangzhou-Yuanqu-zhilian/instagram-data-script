"""应用配置模块。

该模块统一从环境变量和 `.env` 文件加载配置，
避免数据库、对象存储和抓取参数散落在代码各处。
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """应用运行所需的全部配置项。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = Field(default="Ins Script", alias="APP_NAME")
    app_host: str = Field(default="0.0.0.0", alias="APP_HOST")
    app_port: int = Field(default=8080, alias="APP_PORT")
    app_base_url: str = Field(default="http://127.0.0.1:8080", alias="APP_BASE_URL")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    database_url: str = Field(
        default="postgresql+psycopg://postgres:postgres@127.0.0.1:5432/ins_script",
        alias="DATABASE_URL",
    )
    minio_endpoint: str = Field(default="127.0.0.1:9000", alias="MINIO_ENDPOINT")
    minio_secure: bool = Field(default=False, alias="MINIO_SECURE")
    minio_access_key: str = Field(default="minioadmin", alias="MINIO_ACCESS_KEY")
    minio_secret_key: str = Field(default="minioadmin", alias="MINIO_SECRET_KEY")
    minio_bucket: str = Field(default="instagram-assets", alias="MINIO_BUCKET")
    minio_public_read: bool = Field(default=True, alias="MINIO_PUBLIC_READ")
    minio_public_base_url: str | None = Field(default=None, alias="MINIO_PUBLIC_BASE_URL")
    instagram_mode: str = Field(default="session", alias="INSTAGRAM_MODE")
    crawl_concurrency: int = Field(default=4, alias="CRAWL_CONCURRENCY")
    request_timeout: int = Field(default=30, alias="REQUEST_TIMEOUT")
    sync_max_posts: int = Field(default=24, alias="SYNC_MAX_POSTS")
    playwright_headless: bool = Field(default=False, alias="PLAYWRIGHT_HEADLESS")
    playwright_user_data_dir: str = Field(default="data/playwright", alias="PLAYWRIGHT_USER_DATA_DIR")
    playwright_downloads_dir: str = Field(default="data/downloads", alias="PLAYWRIGHT_DOWNLOADS_DIR")
    playwright_navigation_timeout_ms: int = Field(default=45000, alias="PLAYWRIGHT_NAVIGATION_TIMEOUT_MS")
    playwright_login_wait_seconds: int = Field(default=300, alias="PLAYWRIGHT_LOGIN_WAIT_SECONDS")
    playwright_slow_mo_ms: int = Field(default=0, alias="PLAYWRIGHT_SLOW_MO_MS")
    playwright_auto_open_workspace: bool = Field(default=True, alias="PLAYWRIGHT_AUTO_OPEN_WORKSPACE")
    playwright_browser_channel: str = Field(default="chrome", alias="PLAYWRIGHT_BROWSER_CHANNEL")
    playwright_locale: str = Field(default="zh-CN", alias="PLAYWRIGHT_LOCALE")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """返回进程级缓存的配置对象。"""

    return Settings()
