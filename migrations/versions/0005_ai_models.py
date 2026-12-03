"""multiple ai models with an active flag and health status

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-03 16:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_STATUS = sa.Enum(
    "untested", "ok", "unavailable", "error", name="aistatus", native_enum=False, length=32
)


def upgrade() -> None:
    op.create_table(
        "ai_models",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("model", sa.String(length=255), nullable=False),
        sa.Column("api_key_enc", sa.LargeBinary(), nullable=False),
        sa.Column("base_url", sa.String(length=500), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("status", _STATUS, nullable=False),
        sa.Column("status_detail", sa.String(length=300), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_ai_models_one_active",
        "ai_models",
        ["is_active"],
        unique=True,
        sqlite_where=sa.text("is_active"),
        postgresql_where=sa.text("is_active"),
    )
    # The single saved config (if any) becomes the active model.
    op.execute(
        "INSERT INTO ai_models "
        "(model, api_key_enc, base_url, is_active, status, created_at, updated_at) "
        "SELECT model, api_key_enc, base_url, TRUE, 'untested', updated_at, updated_at "
        "FROM ai_config"
    )
    op.drop_table("ai_config")


def downgrade() -> None:
    op.create_table(
        "ai_config",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("model", sa.String(length=255), nullable=False),
        sa.Column("api_key_enc", sa.LargeBinary(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("base_url", sa.String(length=500), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_ai_config_single_row"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.execute(
        "INSERT INTO ai_config (id, model, api_key_enc, updated_at, base_url) "
        "SELECT 1, model, api_key_enc, updated_at, base_url FROM ai_models WHERE is_active"
    )
    op.drop_index("uq_ai_models_one_active", table_name="ai_models")
    op.drop_table("ai_models")
