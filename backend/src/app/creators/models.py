from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class Creator(Base):
    """Single-owner Workspace persistence anchor (historical table name: creators).

    Legacy/operator creators may be ownerless; product creation requires an owner.
    """

    __tablename__ = "creators"
    __table_args__ = (
        CheckConstraint("preferred_language IN ('ru', 'en')", name="creator_preferred_language"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), unique=True
    )
    display_name: Mapped[str] = mapped_column(String(255))
    preferred_language: Mapped[str] = mapped_column(String(2), default="en", server_default="en")
    onboarding_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class LegacyArtifactAccount(Base):
    """Account ownership sidecar; immutable historical artifact bytes stay intact."""

    __tablename__ = "legacy_artifact_accounts"
    artifact_kind: Mapped[str] = mapped_column(String(64), primary_key=True)
    artifact_id: Mapped[UUID] = mapped_column(primary_key=True)
    social_account_id: Mapped[UUID] = mapped_column(ForeignKey("social_accounts.id"))


class CreatorProfileBaseline(Base):
    """Immutable deterministic evidence snapshot for a creator profile baseline."""

    __tablename__ = "creator_profile_baselines"
    __table_args__ = (
        UniqueConstraint("creator_id", "version", name="creator_profile_baseline_version"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[str] = mapped_column(String(32))
    evidence: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CreatorFeaturePerformancePattern(Base):
    """Immutable creator-scoped, observational feature/performance evidence."""

    __tablename__ = "creator_feature_performance_patterns"
    __table_args__ = (
        UniqueConstraint(
            "creator_id", "version", name="creator_feature_performance_pattern_version"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[str] = mapped_column(String(32))
    analysis_version: Mapped[str] = mapped_column(String(64))
    evidence: Mapped[dict[str, object]] = mapped_column(JSONB)
    lineage: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
