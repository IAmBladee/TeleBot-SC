"""enhancements for continuous membership, persistent support, broadcasts, and incidents

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-05

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- users indexes ---
    op.create_index("ix_users_last_active_at", "users", ["last_active_at"])
    op.create_index("ix_users_is_banned", "users", ["is_banned"])

    # --- settings maintenance_message ---
    op.add_column("settings", sa.Column("maintenance_message", sa.Text(), nullable=True))

    # --- messages metadata & retention index ---
    op.add_column("messages", sa.Column("file_id", sa.String(255), nullable=True))
    op.add_column("messages", sa.Column("telegram_message_id", sa.BigInteger(), nullable=True))
    op.create_index("ix_messages_created_at", "messages", ["created_at"])

    # --- user_memberships ---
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

    # --- broadcast_logs additions (safe defaults for existing rows) ---
    op.add_column("broadcast_logs", sa.Column("admin_id", sa.BigInteger(), nullable=True))
    op.add_column(
        "broadcast_logs",
        sa.Column("status", sa.String(32), nullable=False, server_default="completed"),
    )
    op.add_column("broadcast_logs", sa.Column("message_text", sa.Text(), nullable=True))
    op.add_column("broadcast_logs", sa.Column("source_chat_id", sa.BigInteger(), nullable=True))
    op.add_column("broadcast_logs", sa.Column("source_message_id", sa.BigInteger(), nullable=True))
    op.add_column("broadcast_logs", sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("broadcast_logs", sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "broadcast_logs",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute("UPDATE broadcast_logs SET updated_at = created_at WHERE updated_at IS NULL")
    op.add_column("broadcast_logs", sa.Column("error_summary", sa.Text(), nullable=True))
    op.create_index("ix_broadcast_logs_admin_id", "broadcast_logs", ["admin_id"])
    op.create_index("ix_broadcast_logs_status", "broadcast_logs", ["status"])
    op.create_index("ix_broadcast_logs_created_at", "broadcast_logs", ["created_at"])

    # --- broadcast_deliveries ---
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
    op.drop_index("ix_incident_states_is_active", table_name="incident_states")
    op.drop_index("ix_incident_states_incident_key", table_name="incident_states")
    op.drop_table("incident_states")

    op.drop_index("ix_broadcast_deliveries_broadcast_status", table_name="broadcast_deliveries")
    op.drop_index("ix_broadcast_deliveries_broadcast_id", table_name="broadcast_deliveries")
    op.drop_table("broadcast_deliveries")

    op.drop_index("ix_broadcast_logs_created_at", table_name="broadcast_logs")
    op.drop_index("ix_broadcast_logs_status", table_name="broadcast_logs")
    op.drop_index("ix_broadcast_logs_admin_id", table_name="broadcast_logs")
    op.drop_column("broadcast_logs", "error_summary")
    op.drop_column("broadcast_logs", "updated_at")
    op.drop_column("broadcast_logs", "completed_at")
    op.drop_column("broadcast_logs", "started_at")
    op.drop_column("broadcast_logs", "source_message_id")
    op.drop_column("broadcast_logs", "source_chat_id")
    op.drop_column("broadcast_logs", "message_text")
    op.drop_column("broadcast_logs", "status")
    op.drop_column("broadcast_logs", "admin_id")

    op.drop_index("ix_support_mappings_created_at", table_name="support_mappings")
    op.drop_index("ix_support_mappings_user_id", table_name="support_mappings")
    op.drop_table("support_mappings")

    op.drop_index("ix_user_memberships_user_member", table_name="user_memberships")
    op.drop_index("ix_user_memberships_chat_id", table_name="user_memberships")
    op.drop_index("ix_user_memberships_user_id", table_name="user_memberships")
    op.drop_table("user_memberships")

    op.drop_index("ix_messages_created_at", table_name="messages")
    op.drop_column("messages", "telegram_message_id")
    op.drop_column("messages", "file_id")

    op.drop_column("settings", "maintenance_message")

    op.drop_index("ix_users_is_banned", table_name="users")
    op.drop_index("ix_users_last_active_at", table_name="users")
