# ABOUTME: Per-user account tables — saved searches, watchlist items, notifications, Discord webhooks — FK'd to users.id (ondelete CASCADE).
# ABOUTME: Notifications carry the uq_notifications_watchlist_dedup partial unique index the matcher relies on for ON CONFLICT dedup.
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class DiscordAlertState(StrEnum):
    """Where a notification stands in Discord delivery. NULL in the column means never queued."""

    PENDING = "pending"
    DELIVERED = "delivered"      # shown in an embed Discord accepted
    SUMMARIZED = "summarized"    # counted in a message's "N more"
    DROPPED = "dropped"          # no longer worth sending; still listed in the app


class WebhookStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


class SavedSearch(Base):
    __tablename__ = "saved_searches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    search_parameters: Mapped[Any] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_saved_searches_user_name"),)


class WatchlistItem(Base):
    __tablename__ = "watchlist_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    type_id: Mapped[int] = mapped_column(Integer, nullable=False)
    type_name: Mapped[str] = mapped_column(String(255), nullable=False)
    max_price: Mapped[Optional[float]] = mapped_column(Numeric(20, 2), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (UniqueConstraint("user_id", "type_id", name="uq_watchlist_items_user_type"),)


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    # contract_id is NOT a foreign key: contracts are upsert-only external data, and a
    # pruned/wiped contract must never cascade-delete a user's notification history (design §4.2).
    contract_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    watch_type_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    price: Mapped[Optional[float]] = mapped_column(Numeric(20, 2), nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # The Discord queue. Only the matcher writes "pending", and only at insert: nothing turns
    # NULL into "pending", so saving a webhook can never flood it with older notifications.
    discord_state: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    discord_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    discord_delivered_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index("ix_notifications_user_is_read", "user_id", "is_read"),
        Index("ix_notifications_user_created_at", "user_id", "created_at"),
        # Partial unique index — the matcher's ON CONFLICT dedup target. The predicate keeps
        # the constraint from binding future notification types whose dedup columns are NULL
        # (NULLs are distinct in Postgres unique indexes); the matcher always populates both
        # dedup columns for watchlist_match rows (design §4.4).
        Index(
            "uq_notifications_watchlist_dedup",
            "user_id",
            "contract_id",
            "watch_type_id",
            unique=True,
            postgresql_where=text("type = 'watchlist_match'"),
        ),
        Index(
            "ix_notifications_discord_pending",
            "user_id",
            postgresql_where=text("discord_state = 'pending'"),
        ),
        CheckConstraint(
            "discord_state IN ('pending', 'delivered', 'summarized', 'dropped')",
            name="ck_notifications_discord_state",
        ),
    )


class DiscordWebhook(Base):
    """The one Discord channel a user's watchlist alerts are posted to.

    The webhook URL is a credential, so only its encrypted id and token are kept.
    """

    __tablename__ = "discord_webhooks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    credential_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    # Who saved it. Login deletes the webhook when a character changes owner, but a release
    # without that step may have handled the login, so every use compares this with
    # users.owner_hash.
    owner_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # Last digits of the webhook id, which is not secret, so a user can tell webhooks apart.
    id_hint: Mapped[str] = mapped_column(String(4), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    disabled_reason: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    disabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Drives backoff. Restarts at 1 when failures change between refusals and any other kind,
    # so while last_failure is "rejected" it counts refusals in a row.
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_failure: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # The per-webhook send limiter. Kept here because Valkey may evict it (DEPLOY-3).
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Claim held while a send is in progress; replacing the webhook clears it.
    lease_token: Mapped[Optional[uuid.UUID]] = mapped_column(Uuid, nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_delivered_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("user_id", name="uq_discord_webhooks_user_id"),
        CheckConstraint("status IN ('active', 'disabled')", name="ck_discord_webhooks_status"),
        CheckConstraint(
            "disabled_reason IN ('gone', 'unauthorized', 'rejected')",
            name="ck_discord_webhooks_disabled_reason",
        ),
    )
