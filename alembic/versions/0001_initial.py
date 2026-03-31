"""创建首版 Instagram 抓取工作台所需的数据表。

该迁移建立账号、帖子、媒体项和抓取运行记录四张核心表，
用于支撑增量同步、对象存储状态追踪和页面展示。
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """创建应用首版所需的数据库表结构。"""

    op.create_table(
        "accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(length=255), nullable=False, unique=True),
        sa.Column("mode", sa.String(length=32), nullable=False, server_default="public"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="idle"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_crawled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_accounts_username", "accounts", ["username"], unique=True)

    op.create_table(
        "crawl_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mode", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="running"),
        sa.Column("scanned_posts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("new_posts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("recovered_posts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_posts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "posts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("shortcode", sa.String(length=64), nullable=False, unique=True),
        sa.Column("url", sa.String(length=1024), nullable=False),
        sa.Column("caption", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("post_type", sa.String(length=32), nullable=False, server_default="post"),
        sa.Column("media_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("crawl_status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_posts_account_published", "posts", ["account_id", "published_at"], unique=False)
    op.create_index("ix_posts_shortcode", "posts", ["shortcode"], unique=True)

    op.create_table(
        "media_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("media_type", sa.String(length=32), nullable=False),
        sa.Column("source_url", sa.String(length=2048), nullable=False),
        sa.Column("preview_url", sa.String(length=2048), nullable=True),
        sa.Column("object_key", sa.String(length=1024), nullable=True),
        sa.Column("mime_type", sa.String(length=255), nullable=True),
        sa.Column("file_size", sa.BigInteger(), nullable=True),
        sa.Column("checksum_sha256", sa.String(length=128), nullable=True),
        sa.Column("upload_status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("post_id", "position", name="uq_media_items_post_position"),
    )
    op.create_index("ix_media_items_post_status", "media_items", ["post_id", "upload_status"], unique=False)


def downgrade() -> None:
    """删除首版创建的数据库对象。"""

    op.drop_index("ix_media_items_post_status", table_name="media_items")
    op.drop_table("media_items")
    op.drop_index("ix_posts_shortcode", table_name="posts")
    op.drop_index("ix_posts_account_published", table_name="posts")
    op.drop_table("posts")
    op.drop_table("crawl_runs")
    op.drop_index("ix_accounts_username", table_name="accounts")
    op.drop_table("accounts")
