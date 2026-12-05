"""reconcile all 0001 and 0002 columns, tables, and indexes safely

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-05

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_column(inspector, table: str, column: sa.Column) -> None:
    existing = {col["name"] for col in inspector.get_columns(table)}
    if column.name not in existing:
        op.add_column(table, column)


def _ensure_index(inspector, table: str, index_name: str, columns: list[str], *, unique: bool = False) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table)}
    # Also check unique constraints so we don't collide with existing unique indexes
    unique_cols = {tuple(uc["column_names"]) for uc in inspector.get_unique_constraints(table)}
    if index_name not in existing and not (unique and tuple(columns) in unique_cols):
        op.create_index(index_name, table, columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    # --- users ---
    if "users" in tables:
        _ensure_column(inspector, "users", sa.Column("username", sa.String(255), nullable=True))
        _ensure_column(inspector, "users", sa.Column("first_name", sa.String(255), nullable=True))
        _ensure_column(inspector, "users", sa.Column("joined_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(inspector, "users", sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(
            inspector,
            "users",
            sa.Column("is_banned", sa.Boolean(), server_default=sa.false(), nullable=False),
        )
        _ensure_column(
            inspector,
            "users",
            sa.Column("is_admin", sa.Boolean(), server_default=sa.false(), nullable=False),
        )
        _ensure_index(inspector, "users", "ix_users_telegram_id", ["telegram_id"], unique=True)
        _ensure_index(inspector, "users", "ix_users_last_active_at", ["last_active_at"])
        _ensure_index(inspector, "users", "ix_users_is_banned", ["is_banned"])

    # --- settings ---
    if "settings" in tables:
        _ensure_column(
            inspector,
            "settings",
            sa.Column("welcome_message", sa.Text(), server_default="Welcome!", nullable=False),
        )
        _ensure_column(
            inspector,
            "settings",
            sa.Column("maintenance_mode", sa.Boolean(), server_default=sa.false(), nullable=False),
        )
        _ensure_column(inspector, "settings", sa.Column("maintenance_message", sa.Text(), nullable=True))

    # --- messages ---
    if "messages" in tables:
        _ensure_column(inspector, "messages", sa.Column("content_reference", sa.Text(), nullable=True))
        _ensure_column(inspector, "messages", sa.Column("file_id", sa.String(255), nullable=True))
        _ensure_column(inspector, "messages", sa.Column("telegram_message_id", sa.BigInteger(), nullable=True))
        _ensure_column(inspector, "messages", sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_index(inspector, "messages", "ix_messages_sender_id", ["sender_id"])
        _ensure_index(inspector, "messages", "ix_messages_receiver_id", ["receiver_id"])
        _ensure_index(inspector, "messages", "ix_messages_created_at", ["created_at"])

    # --- broadcast_logs ---
    if "broadcast_logs" in tables:
        _ensure_column(inspector, "broadcast_logs", sa.Column("admin_id", sa.BigInteger(), nullable=True))
        _ensure_column(
            inspector,
            "broadcast_logs",
            sa.Column("status", sa.String(32), server_default="completed", nullable=False),
        )
        _ensure_column(inspector, "broadcast_logs", sa.Column("message_text", sa.Text(), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("source_chat_id", sa.BigInteger(), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("source_message_id", sa.BigInteger(), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("total_users", sa.Integer(), server_default="0", nullable=False))
        _ensure_column(inspector, "broadcast_logs", sa.Column("success_count", sa.Integer(), server_default="0", nullable=False))
        _ensure_column(inspector, "broadcast_logs", sa.Column("failed_count", sa.Integer(), server_default="0", nullable=False))
        _ensure_column(inspector, "broadcast_logs", sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("error_summary", sa.Text(), nullable=True))
        _ensure_index(inspector, "broadcast_logs", "ix_broadcast_logs_admin_id", ["admin_id"])
        _ensure_index(inspector, "broadcast_logs", "ix_broadcast_logs_status", ["status"])
        _ensure_index(inspector, "broadcast_logs", "ix_broadcast_logs_created_at", ["created_at"])


def downgrade() -> None:
    pass
