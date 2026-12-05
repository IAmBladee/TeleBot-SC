"""reconcile schema to ensure all 0002 tables, columns, and indexes exist

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-05

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_index(inspector, table: str, index_name: str, columns: list[str], *, unique: bool = False) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table)}
    if index_name not in existing:
        op.create_index(index_name, table, columns, unique=unique)


def _ensure_column(inspector, table: str, column: sa.Column) -> None:
    existing = {col["name"] for col in inspector.get_columns(table)}
    if column.name not in existing:
        op.add_column(table, column)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    # --- users indexes ---
    if "users" in tables:
        _ensure_index(inspector, "users", "ix_users_last_active_at", ["last_active_at"])
        _ensure_index(inspector, "users", "ix_users_is_banned", ["is_banned"])

    # --- settings columns ---
    if "settings" in tables:
        _ensure_column(inspector, "settings", sa.Column("maintenance_message", sa.Text(), nullable=True))

    # --- messages columns & index ---
    if "messages" in tables:
        _ensure_column(inspector, "messages", sa.Column("file_id", sa.String(255), nullable=True))
        _ensure_column(inspector, "messages", sa.Column("telegram_message_id", sa.BigInteger(), nullable=True))
        _ensure_index(inspector, "messages", "ix_messages_created_at", ["created_at"])

    # --- user_memberships ---
    if "user_memberships" not in tables:
        op.create_table(
            "user_memberships",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("chat_id", sa.String(255), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="unknown"),
            sa.Column("is_member", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_changed_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("user_id", "chat_id", name="uq_user_memberships_user_chat"),
        )
        op.create_index("ix_user_memberships_user_id", "user_memberships", ["user_id"])
        op.create_index("ix_user_memberships_chat_id", "user_memberships", ["chat_id"])
        op.create_index("ix_user_memberships_user_member", "user_memberships", ["user_id", "is_member"])

    # --- support_mappings ---
    if "support_mappings" not in tables:
        op.create_table(
            "support_mappings",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("admin_id", sa.BigInteger(), nullable=False),
            sa.Column("admin_message_id", sa.BigInteger(), nullable=False),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("user_chat_id", sa.BigInteger(), nullable=False),
            sa.Column("user_message_id", sa.BigInteger(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("admin_id", "admin_message_id", name="uq_support_mapping_admin_msg"),
        )
        op.create_index("ix_support_mappings_user_id", "support_mappings", ["user_id"])
        op.create_index("ix_support_mappings_created_at", "support_mappings", ["created_at"])

    # --- broadcast_logs columns & indexes ---
    if "broadcast_logs" in tables:
        _ensure_column(inspector, "broadcast_logs", sa.Column("admin_id", sa.BigInteger(), nullable=True))
        _ensure_column(
            inspector,
            "broadcast_logs",
            sa.Column("status", sa.String(32), nullable=False, server_default="completed"),
        )
        _ensure_column(inspector, "broadcast_logs", sa.Column("message_text", sa.Text(), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("source_chat_id", sa.BigInteger(), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("source_message_id", sa.BigInteger(), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
        _ensure_column(inspector, "broadcast_logs", sa.Column("error_summary", sa.Text(), nullable=True))
        op.execute("UPDATE broadcast_logs SET updated_at = created_at WHERE updated_at IS NULL")
        _ensure_index(inspector, "broadcast_logs", "ix_broadcast_logs_admin_id", ["admin_id"])
        _ensure_index(inspector, "broadcast_logs", "ix_broadcast_logs_status", ["status"])
        _ensure_index(inspector, "broadcast_logs", "ix_broadcast_logs_created_at", ["created_at"])

    # --- broadcast_deliveries ---
    if "broadcast_deliveries" not in tables:
        op.create_table(
            "broadcast_deliveries",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "broadcast_id",
                sa.Integer(),
                sa.ForeignKey("broadcast_logs.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.String(255), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("broadcast_id", "user_id", name="uq_broadcast_delivery_broadcast_user"),
        )
        op.create_index("ix_broadcast_deliveries_broadcast_id", "broadcast_deliveries", ["broadcast_id"])
        op.create_index(
            "ix_broadcast_deliveries_broadcast_status",
            "broadcast_deliveries",
            ["broadcast_id", "status"],
        )

    # --- incident_states ---
    if "incident_states" not in tables:
        op.create_table(
            "incident_states",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("incident_key", sa.String(255), nullable=False),
            sa.Column("severity", sa.String(16), nullable=False),
            sa.Column("component", sa.String(128), nullable=False),
            sa.Column("error_type", sa.String(128), nullable=False),
            sa.Column("occurrence_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("last_message", sa.Text(), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_incident_states_incident_key", "incident_states", ["incident_key"], unique=True)
        op.create_index("ix_incident_states_is_active", "incident_states", ["is_active"])


def downgrade() -> None:
    # Reconciliation migration is non-destructive on downgrade.
    pass
