"""MinIO 对象存储服务。"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from minio import Minio
from minio.error import S3Error

from app.config import get_settings

logger = logging.getLogger(__name__)


class ObjectStorage:
    """封装应用对 MinIO 的读写行为。"""

    def __init__(self) -> None:
        self._settings = get_settings()
        self._bucket = self._settings.minio_bucket
        self._public_read_enabled = self._settings.minio_public_read
        self._public_base_url = self._resolve_public_base_url()
        self._bucket_ready = False
        self._client = Minio(
            self._settings.minio_endpoint,
            access_key=self._settings.minio_access_key,
            secret_key=self._settings.minio_secret_key,
            secure=self._settings.minio_secure,
        )
        logger.info(
            "ObjectStorage 已初始化。 endpoint=%s secure=%s bucket=%s public_read=%s public_base_url=%s",
            self._settings.minio_endpoint,
            self._settings.minio_secure,
            self._bucket,
            self._public_read_enabled,
            self._public_base_url,
        )

    def _resolve_public_base_url(self) -> str:
        """解析对象存储对浏览器可见的公开基地址。

        `MINIO_ENDPOINT` 往往描述的是 SDK 连接地址，但浏览器直接访问公开对象时，
        可能需要走另一套域名、反向代理或端口。因此这里允许通过
        `MINIO_PUBLIC_BASE_URL` 显式覆盖；若未提供，则退回到基于 endpoint 的直连地址。
        """

        configured_base_url = (self._settings.minio_public_base_url or "").strip()
        if configured_base_url:
            if "://" not in configured_base_url:
                scheme = "https" if self._settings.minio_secure else "http"
                configured_base_url = f"{scheme}://{configured_base_url}"
            return configured_base_url.rstrip("/")

        scheme = "https" if self._settings.minio_secure else "http"
        return f"{scheme}://{self._settings.minio_endpoint}".rstrip("/")

    def _build_public_read_policy(self) -> str:
        """构建桶的公开只读策略。

        这里故意只开放 `GetObject`，而不开放 `ListBucket`，避免对象虽然可直接访问，
        但整个桶目录被匿名遍历，尽量把公开范围收敛到“已知对象键可读”。
        """

        return json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": [f"arn:aws:s3:::{self._bucket}/*"],
                    }
                ],
            },
            ensure_ascii=True,
            separators=(",", ":"),
        )

    def _ensure_public_read_policy(self) -> None:
        """确保桶策略收敛到公开只读状态。

        当部署目标从“私有桶 + 预签名”切换到“公开桶直链”时，
        最容易遗漏的就是对象明明上传成功，但桶策略仍停留在旧的私有模式。
        这里在应用启动后的首次桶检查时主动校准策略，减少人工漏配。
        """

        logger.info("开始同步对象存储桶公开读策略。 bucket=%s", self._bucket)
        self._client.set_bucket_policy(self._bucket, self._build_public_read_policy())
        logger.info("对象存储桶公开读策略已同步。 bucket=%s", self._bucket)

    def ensure_bucket(self) -> None:
        """确保业务使用的桶已经存在，并同步访问策略。

        该检查在进程内只会执行一次，避免每次上传都重复请求桶元数据。
        如果启用了公开读，则首次初始化时会顺带把桶策略切到公开只读。
        """

        if self._bucket_ready:
            return

        if not self._client.bucket_exists(self._bucket):
            logger.info("对象存储桶不存在，准备创建。 bucket=%s", self._bucket)
            self._client.make_bucket(self._bucket)
            logger.info("对象存储桶创建完成。 bucket=%s", self._bucket)
        if self._public_read_enabled:
            self._ensure_public_read_policy()
        self._bucket_ready = True

    def object_exists(self, object_key: str | None) -> bool:
        """检查指定对象是否存在。"""

        if not object_key:
            return False

        try:
            self._client.stat_object(self._bucket, object_key)
            logger.debug("对象存在检查命中。 bucket=%s object_key=%s", self._bucket, object_key)
            return True
        except S3Error:
            logger.debug("对象存在检查未命中。 bucket=%s object_key=%s", self._bucket, object_key)
            return False

    def upload_file(self, object_key: str, local_path: Path, content_type: str | None = None) -> None:
        """把本地临时文件上传到对象存储。"""

        self.ensure_bucket()
        logger.info("开始上传文件到对象存储。 bucket=%s object_key=%s local_path=%s", self._bucket, object_key, local_path)
        self._client.fput_object(self._bucket, object_key, str(local_path), content_type=content_type)
        logger.info("文件上传到对象存储完成。 bucket=%s object_key=%s", self._bucket, object_key)

    def download_object_to_path(self, object_key: str, target_path: Path) -> None:
        """把对象存储中的文件下载到本地目标路径。

        导出账号数据时，需要把 MinIO 中已经保存过的媒体重新整理到仓库 `data/exports`
        下。这里统一封装下载逻辑，避免导出服务直接感知底层 SDK 细节。
        """

        self.ensure_bucket()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        logger.info("开始从对象存储下载文件。 bucket=%s object_key=%s target=%s", self._bucket, object_key, target_path)
        self._client.fget_object(self._bucket, object_key, str(target_path))
        logger.info("对象存储文件下载完成。 bucket=%s object_key=%s target=%s", self._bucket, object_key, target_path)

    def build_proxy_url(self, post_id: int, media_id: int) -> str:
        """返回供前端访问的后端代理地址。

        该地址主要用于两类场景：
        1. 显式关闭公开读时，继续走历史上的后端代理模式；
        2. 兼容数据库里已落库的旧代理地址，避免公开化改造后旧链接全部失效。
        """

        return f"/media/{post_id}/{media_id}"

    def is_public_read_enabled(self) -> bool:
        """返回当前是否启用了桶公开读模式。"""

        return self._public_read_enabled

    def build_public_object_url(self, object_key: str) -> str:
        """根据对象键构建稳定的公开访问地址。"""

        encoded_object_key = quote(object_key.lstrip("/"), safe="/")
        return f"{self._public_base_url}/{self._bucket}/{encoded_object_key}"

    def build_access_url(self, post_id: int, media_id: int, object_key: str | None = None) -> str:
        """统一返回媒体的推荐访问地址。

        在公开读模式下优先返回对象直链，减少后端重定向和预签名刷新成本；
        否则回退到历史代理地址，保持私有桶部署可用。
        """

        if self._public_read_enabled and object_key:
            return self.build_public_object_url(object_key)
        return self.build_proxy_url(post_id, media_id)

    def build_presigned_url(self, object_key: str, expires_seconds: int = 3600) -> str:
        """生成短期预签名下载链接。

        页面播放视频时需要浏览器能够分段访问，
        直接重定向到 MinIO 的预签名地址比后端逐字节代理更轻量。
        """

        return self._client.presigned_get_object(
            self._bucket,
            object_key,
            expires=timedelta(seconds=expires_seconds),
        )
