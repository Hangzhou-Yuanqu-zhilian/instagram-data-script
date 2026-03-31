"""对象存储访问策略与 URL 生成测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.config import get_settings
from app.services.storage import ObjectStorage


def test_build_public_object_url_uses_configured_public_base_url(monkeypatch: object) -> None:
    """公开对象地址应优先使用显式配置的对外基地址。"""

    monkeypatch.setenv("MINIO_PUBLIC_BASE_URL", "https://assets.example.com")
    monkeypatch.setenv("MINIO_PUBLIC_READ", "true")
    get_settings.cache_clear()

    try:
        storage = ObjectStorage()
        assert (
            storage.build_public_object_url("instagram/demo user/00.jpg")
            == "https://assets.example.com/instagram-assets/instagram/demo%20user/00.jpg"
        )
    finally:
        get_settings.cache_clear()


def test_build_access_url_falls_back_to_proxy_when_public_read_disabled(monkeypatch: object) -> None:
    """关闭公开读后，媒体地址应继续走历史代理路由。"""

    monkeypatch.setenv("MINIO_PUBLIC_READ", "false")
    monkeypatch.delenv("MINIO_PUBLIC_BASE_URL", raising=False)
    get_settings.cache_clear()

    try:
        storage = ObjectStorage()
        assert storage.build_access_url(12, 34, "instagram/demo/00.jpg") == "/media/12/34"
    finally:
        get_settings.cache_clear()


def test_ensure_bucket_applies_public_read_policy(monkeypatch: object) -> None:
    """首次桶检查时应把桶策略切到公开只读。"""

    monkeypatch.setenv("MINIO_PUBLIC_READ", "true")
    get_settings.cache_clear()

    captured: dict[str, object] = {}

    def fake_set_bucket_policy(bucket: str, policy: str) -> None:
        """记录调用时的桶名与策略内容。"""

        captured["bucket"] = bucket
        captured["policy"] = json.loads(policy)

    try:
        storage = ObjectStorage()
        storage._client = SimpleNamespace(  # type: ignore[assignment]
            bucket_exists=lambda _bucket: True,
            make_bucket=lambda _bucket: None,
            set_bucket_policy=fake_set_bucket_policy,
        )

        storage.ensure_bucket()

        assert captured["bucket"] == "instagram-assets"
        assert captured["policy"] == {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"AWS": ["*"]},
                    "Action": ["s3:GetObject"],
                    "Resource": ["arn:aws:s3:::instagram-assets/*"],
                }
            ],
        }
    finally:
        get_settings.cache_clear()
