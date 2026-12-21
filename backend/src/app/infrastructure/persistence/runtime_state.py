"""Infrastructure-only durable secrets and workflow-dispatch state."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Index, Integer, LargeBinary, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class VaultSecret(Base):
    """AES-GCM encrypted token material; canonical models retain only its opaque ID."""

    __tablename__ = "vault_secrets"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    algorithm: Mapped[str] = mapped_column(String(64), nullable=False)
    key_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutboxEvent(Base):
    """Durable workflow-start intent; payloads must be safe to serialize and inspect."""

    __tablename__ = "outbox_events"
    __table_args__ = (
        Index(
            "credential_refresh_outbox_identity",
            "event_type",
            "deduplication_key",
            unique=True,
            postgresql_where=text("event_type = 'social.credential_refresh.requested'"),
        ),
        Index(
            "decision_refresh_outbox_identity",
            "event_type",
            "deduplication_key",
            unique=True,
            postgresql_where=text("event_type = 'decision.refresh.requested'"),
        ),
        Index(
            "workspace_media_intents",
            "aggregate_id",
            "event_type",
            postgresql_where=text("event_type LIKE 'media.%'"),
        ),
        Index(
            "outbox_event_active_deduplication",
            "event_type",
            "deduplication_key",
            unique=True,
            postgresql_where=text("dispatched_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    aggregate_id: Mapped[UUID] = mapped_column(nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    deduplication_key: Mapped[str] = mapped_column(String(255), nullable=False)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[UUID | None] = mapped_column()
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
