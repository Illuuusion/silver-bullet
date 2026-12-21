from datetime import datetime
from enum import Enum, StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class SocialPlatform(StrEnum):
    INSTAGRAM = "instagram"


class ProviderResourceType(StrEnum):
    ACCOUNT = "account"
    CONTENT = "content"
    METRICS = "metrics"


class SocialConnectionStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"
    DISCONNECTED = "disconnected"
    ERROR = "error"


class CredentialUpgradeState(StrEnum):
    REQUIRED = "requires_credential_upgrade"
    UPGRADING = "upgrading"
    RETRY = "upgrade_retry"
    RECONNECT = "reconnect_required"


def _enum_values(enum_type: type[Enum]) -> list[str]:
    return [str(member.value) for member in enum_type]


social_platform_enum = SqlEnum(
    SocialPlatform,
    values_callable=_enum_values,
    length=32,
    native_enum=False,
    create_constraint=False,
)
provider_resource_type_enum = SqlEnum(
    ProviderResourceType,
    values_callable=_enum_values,
    length=32,
    native_enum=False,
    create_constraint=False,
)
social_connection_status_enum = SqlEnum(
    SocialConnectionStatus,
    values_callable=_enum_values,
    length=32,
    native_enum=False,
    create_constraint=False,
)


class SocialConnection(Base):
    """Authorization relationship; token values live only in a secret store."""

    __tablename__ = "social_connections"
    __table_args__ = (
        CheckConstraint("provider IN ('instagram')", name="social_connection_provider"),
        CheckConstraint(
            "status IN ('pending', 'active', 'expired', 'revoked', 'disconnected', 'error')",
            name="social_connection_status",
        ),
        Index(
            "uq_social_connections_provider_subject",
            "provider",
            "provider_issuer",
            "provider_subject_id",
            unique=True,
            postgresql_where=text(
                "provider_subject_id IS NOT NULL AND provider_issuer IS NOT NULL"
            ),
        ),
        Index(
            "uq_social_connections_legacy_subject",
            "provider",
            "provider_subject_id",
            unique=True,
            postgresql_where=text("provider_subject_id IS NOT NULL AND provider_issuer IS NULL"),
        ),
        ForeignKeyConstraint(
            ["social_account_id", "creator_id", "provider"],
            ["social_accounts.id", "social_accounts.creator_id", "social_accounts.platform"],
            name="connection_owned_account",
        ),
        UniqueConstraint("social_account_id", name="connection_account"),
        Index("ix_social_connections_creator_provider", "creator_id", "provider"),
        CheckConstraint("authorization_generation >= 1", name="connection_generation"),
        CheckConstraint(
            "credential_kind IS NULL OR credential_kind IN ('short_lived', 'long_lived')",
            name="connection_credential_kind",
        ),
        CheckConstraint(
            "credential_upgrade_state IS NULL OR credential_upgrade_state IN "
            "('requires_credential_upgrade', 'upgrading', 'upgrade_retry', 'reconnect_required')",
            name="connection_upgrade_state",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    provider: Mapped[SocialPlatform] = mapped_column(social_platform_enum)
    provider_subject_id: Mapped[str | None] = mapped_column(String(255))
    provider_issuer: Mapped[str | None] = mapped_column(String(255))
    social_account_id: Mapped[UUID | None] = mapped_column()
    status: Mapped[SocialConnectionStatus] = mapped_column(social_connection_status_enum)
    granted_scopes: Mapped[list[str]] = mapped_column(JSONB, default=list)
    authorization_generation: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    oauth_operation_hash: Mapped[str | None] = mapped_column(String(64))
    oauth_session_id: Mapped[UUID | None] = mapped_column()
    oauth_generation: Mapped[int | None] = mapped_column(Integer)
    access_token_secret_ref: Mapped[str | None] = mapped_column(String(255))
    refresh_token_secret_ref: Mapped[str | None] = mapped_column(String(255))
    access_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credential_kind: Mapped[str | None] = mapped_column(String(32))
    credential_issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credential_upgrade_state: Mapped[str | None] = mapped_column(String(32))
    upgrade_attempt_id: Mapped[UUID | None] = mapped_column()
    upgrade_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_attempt_id: Mapped[UUID | None] = mapped_column()
    refresh_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SocialAccount(Base):
    """Canonical creator-owned social account, independent of provider SDK types."""

    __tablename__ = "social_accounts"
    __table_args__ = (
        CheckConstraint("platform IN ('instagram')", name="social_account_platform"),
        UniqueConstraint("id", "creator_id", "platform", name="social_account_owner_platform"),
        UniqueConstraint("id", "creator_id", name="account_workspace"),
        UniqueConstraint(
            "platform",
            "identifier_namespace",
            "external_account_id",
            name="account_namespaced_identity",
        ),
        UniqueConstraint(
            "platform", "external_account_id", name="social_account_provider_identity"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    platform: Mapped[SocialPlatform] = mapped_column(social_platform_enum)
    external_account_id: Mapped[str] = mapped_column(String(255))
    identifier_namespace: Mapped[str] = mapped_column(
        String(64), default="instagram-graph-user", server_default="instagram-graph-user"
    )
    handle: Mapped[str | None] = mapped_column(String(255))
    display_name: Mapped[str | None] = mapped_column(String(255))
    account_type: Mapped[str | None] = mapped_column(String(64))
    raw_payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    provider_api_version: Mapped[str | None] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SocialAccountSyncState(Base):
    """Durable, provider-neutral content reconciliation state without provider cursors."""

    __tablename__ = "social_account_sync_states"
    __table_args__ = (
        UniqueConstraint("social_account_id", "sync_kind", name="social_account_sync_state_kind"),
        Index("ix_social_account_sync_states_account", "social_account_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    social_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("social_accounts.id", ondelete="CASCADE"), nullable=False
    )
    sync_kind: Mapped[str] = mapped_column(String(64), nullable=False, default="content")
    last_successful_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_started_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    latest_known_provider_content_id: Mapped[str | None] = mapped_column(String(255))
    latest_known_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_result: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ProviderPayload(Base):
    """Immutable raw provider payload envelope used to make ingestion auditable and idempotent."""

    __tablename__ = "provider_payloads"
    __table_args__ = (
        CheckConstraint("platform IN ('instagram')", name="provider_payload_platform"),
        CheckConstraint(
            "resource_type IN ('account', 'content', 'metrics')",
            name="provider_payload_resource_type",
        ),
        UniqueConstraint(
            "platform",
            "resource_type",
            "external_id",
            "payload_sha256",
            name="provider_payload_identity",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    platform: Mapped[SocialPlatform] = mapped_column(social_platform_enum)
    resource_type: Mapped[ProviderResourceType] = mapped_column(provider_resource_type_enum)
    external_id: Mapped[str] = mapped_column(String(255))
    social_account_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("social_accounts.id", ondelete="SET NULL")
    )
    content_item_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("content_items.id", ondelete="SET NULL")
    )
    payload_sha256: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    provider_api_version: Mapped[str | None] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
