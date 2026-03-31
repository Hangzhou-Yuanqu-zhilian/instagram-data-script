"""为 posts 表补充摘要字段。

新增对象存储可访问地址、封面地址、视频地址和点赞数，
便于前端和外部接口直接从帖子级别读取常用信息。
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0002_add_post_summary_fields"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """为 posts 表新增摘要字段。"""

    op.add_column("posts", sa.Column("like_count", sa.Integer(), nullable=True))
    op.add_column("posts", sa.Column("storage_url", sa.String(length=2048), nullable=True))
    op.add_column("posts", sa.Column("cover_url", sa.String(length=2048), nullable=True))
    op.add_column("posts", sa.Column("video_url", sa.String(length=2048), nullable=True))


def downgrade() -> None:
    """删除 posts 表新增的摘要字段。"""

    op.drop_column("posts", "video_url")
    op.drop_column("posts", "cover_url")
    op.drop_column("posts", "storage_url")
    op.drop_column("posts", "like_count")
