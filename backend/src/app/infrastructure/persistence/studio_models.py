"""Studio mutable notes/jobs and immutable source profiles/script revisions."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class StudioNote(Base):
    __tablename__ = "studio_notes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["social_account_id", "creator_id"],
            ["social_accounts.id", "social_accounts.creator_id"],
            name="studio_notes_account_workspace",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), index=True)
    social_account_id: Mapped[UUID | None] = mapped_column(index=True)
    note: Mapped[str] = mapped_column(String(6000))
    language: Mapped[str] = mapped_column(String(2))
    version: Mapped[int] = mapped_column(default=1)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StudioJob(Base):
    __tablename__ = "studio_jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["social_account_id", "creator_id"],
            ["social_accounts.id", "social_accounts.creator_id"],
            name="studio_jobs_account_workspace",
        ),
        UniqueConstraint("creator_id", "command_id", name="studio_command"),
        CheckConstraint("kind IN ('profile', 'script')", name="studio_job_kind"),
        CheckConstraint(
            "state IN ('queued', 'processing', 'completed', 'partial', 'metadata_only', "
            "'failed', 'canceled')",
            name="studio_job_state",
        ),
        Index("studio_job_queue", "state", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"))
    social_account_id: Mapped[UUID | None] = mapped_column(index=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    session_id: Mapped[UUID] = mapped_column(ForeignKey("user_sessions.id"))
    command_id: Mapped[UUID] = mapped_column()
    kind: Mapped[str] = mapped_column(String(16))
    target_id: Mapped[UUID] = mapped_column()
    state: Mapped[str] = mapped_column(String(16), default="queued")
    error: Mapped[str | None] = mapped_column(String(64))
    request: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result_id: Mapped[UUID | None] = mapped_column()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReelProfileRow(Base):
    __tablename__ = "reel_profiles"
    __table_args__ = (UniqueConstraint("job_id", name="reel_profile_job"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), index=True)
    content_id: Mapped[UUID] = mapped_column(ForeignKey("content_items.id"), index=True)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("studio_jobs.id"))
    source_token: Mapped[str] = mapped_column(String(64))
    readiness: Mapped[str] = mapped_column(String(16))
    profile: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ScriptRevision(Base):
    __tablename__ = "studio_script_revisions"
    __table_args__ = (
        UniqueConstraint("job_id", name="studio_revision_job"),
        UniqueConstraint("note_id", "version", name="studio_revision_version"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), index=True)
    note_id: Mapped[UUID] = mapped_column(ForeignKey("studio_notes.id"))
    job_id: Mapped[UUID] = mapped_column(ForeignKey("studio_jobs.id"))
    parent_id: Mapped[UUID | None] = mapped_column(ForeignKey("studio_script_revisions.id"))
    version: Mapped[int] = mapped_column()
    script: Mapped[dict[str, Any]] = mapped_column(JSONB)
    context: Mapped[dict[str, Any]] = mapped_column(JSONB)
    provenance: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
