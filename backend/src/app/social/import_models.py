"""Narrow social-account import lifecycle; no credentials or analytical conclusions."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class RecentContentImport(Base):
    __tablename__ = "recent_content_imports"
    __table_args__ = (
        CheckConstraint(
            "state IN ('importing', 'completed', 'partial', 'failed', 'paused')",
            name="recent_import_state",
        ),
        CheckConstraint(
            "max_items BETWEEN 1 AND 50 AND max_pages BETWEEN 1 AND 10 "
            "AND page_size BETWEEN 1 AND 20",
            name="recent_import_bounds",
        ),
        CheckConstraint(
            "discovered >= 0 AND imported >= 0 AND created >= 0 AND skipped >= 0 "
            "AND queued_for_analysis >= 0 AND pages >= 0 "
            "AND (full_history OR (imported <= max_items AND pages <= max_pages))",
            name="recent_import_counts",
        ),
        CheckConstraint("NOT full_history OR catalog_only", name="recent_import_full_catalog"),
        Index(
            "recent_import_active_account",
            "social_account_id",
            unique=True,
            postgresql_where=text("state = 'importing'"),
        ),
        Index("recent_import_account_created", "social_account_id", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), nullable=False)
    social_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("social_accounts.id"), nullable=False
    )
    connection_id: Mapped[UUID] = mapped_column(ForeignKey("social_connections.id"), nullable=False)
    authorization_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="importing")
    max_items: Mapped[int] = mapped_column(Integer, nullable=False)
    max_pages: Mapped[int] = mapped_column(Integer, nullable=False)
    page_size: Mapped[int] = mapped_column(Integer, nullable=False)
    discovered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    imported: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    queued_for_analysis: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pages: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    metrics_available: Mapped[bool] = mapped_column(nullable=False)
    catalog_only: Mapped[bool] = mapped_column(default=False, nullable=False)
    full_history: Mapped[bool] = mapped_column(default=False, nullable=False)
    oldest_found_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checkpoint_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    coverage_error: Mapped[str | None] = mapped_column(String(64))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String(64))
    seen_ids: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    cursor_hashes: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    next_cursor: Mapped[str | None] = mapped_column(String(2048))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        onupdate=func.clock_timestamp(),
        nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
