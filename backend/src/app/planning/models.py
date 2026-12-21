"""Canonical creator-owned planning artifacts."""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class ContentBriefStatus(StrEnum):
    DRAFT = "draft"
    READY = "ready"
    PUBLISHED = "published"


class ContentBrief(Base):
    """A creator draft with immutable baseline or Decision provenance."""

    __tablename__ = "content_briefs"
    __table_args__ = (
        Index(
            "decision_brief_publication",
            "published_content_item_id",
            unique=True,
            postgresql_where=text("source_decision_id IS NOT NULL"),
        ),
        UniqueConstraint("source_decision_id", name="content_brief_decision"),
        CheckConstraint(
            "source_creator_profile_baseline_id IS NOT NULL OR source_decision_id IS NOT NULL",
            name="content_brief_source",
        ),
        CheckConstraint("version > 0", name="content_brief_version"),
        CheckConstraint("status IN ('draft', 'ready', 'published')", name="content_brief_status"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    source_creator_profile_baseline_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("creator_profile_baselines.id", ondelete="RESTRICT"), nullable=True
    )
    source_outcome_learning_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("content_brief_outcome_learnings.id", ondelete="RESTRICT"),
        nullable=True,
    )
    source_strategy_proposal_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("creator_strategy_proposals.id", ondelete="RESTRICT"),
        nullable=True,
    )
    source_decision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("decisions.decision_id", ondelete="RESTRICT"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, server_default="1", nullable=False)
    publication_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_content_item_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("content_items.id", ondelete="RESTRICT"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default=ContentBriefStatus.DRAFT.value)
    creator_context: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    production_plan: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    objective: Mapped[str] = mapped_column(String(500))
    concept: Mapped[str] = mapped_column(String(2000))
    hook: Mapped[str] = mapped_column(String(500))
    intended_content_format: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentBriefOutcomeSnapshot(Base):
    """Immutable deterministic outcome evidence captured for one published brief."""

    __tablename__ = "content_brief_outcome_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "content_brief_id", "version", name="content_brief_outcome_snapshot_version"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    content_brief_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_briefs.id", ondelete="CASCADE")
    )
    published_content_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_items.id", ondelete="RESTRICT")
    )
    version: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[str] = mapped_column(String(32))
    evidence: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentBriefOutcomeLearning(Base):
    """Immutable creator-authored learning tied to one outcome snapshot."""

    __tablename__ = "content_brief_outcome_learnings"
    __table_args__ = (
        Index(
            "content_brief_outcome_learning_brief_created",
            "content_brief_id",
            "created_at",
            "id",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    content_brief_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_briefs.id", ondelete="CASCADE")
    )
    outcome_snapshot_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_brief_outcome_snapshots.id", ondelete="RESTRICT")
    )
    what_worked: Mapped[str] = mapped_column(String(1000))
    what_to_change: Mapped[str] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CreatorStrategyProposal(Base):
    __tablename__ = "creator_strategy_proposals"
    __table_args__ = (
        Index("creator_strategy_proposal_creator_created", "creator_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    source_creator_profile_baseline_id: Mapped[UUID] = mapped_column(
        ForeignKey("creator_profile_baselines.id", ondelete="RESTRICT")
    )
    source_outcome_learning_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("content_brief_outcome_learnings.id", ondelete="RESTRICT"), nullable=True
    )
    hypothesis: Mapped[str] = mapped_column(String(1000))
    recommended_action: Mapped[str] = mapped_column(String(1000))
    evidence: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class StrategyDraft(Base):
    __tablename__ = "strategy_drafts"
    __table_args__ = (
        UniqueConstraint("strategy_proposal_id", "version", name="strategy_draft_version"),
        Index(
            "strategy_draft_creator_proposal_version",
            "creator_id",
            "strategy_proposal_id",
            "version",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    strategy_proposal_id: Mapped[UUID] = mapped_column(
        ForeignKey("creator_strategy_proposals.id", ondelete="CASCADE")
    )
    version: Mapped[int] = mapped_column(Integer)
    model_provider: Mapped[str] = mapped_column(String(64))
    model_name: Mapped[str] = mapped_column(String(256))
    prompt_version: Mapped[str] = mapped_column(String(64))
    output_schema_version: Mapped[str] = mapped_column(String(32))
    output: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
