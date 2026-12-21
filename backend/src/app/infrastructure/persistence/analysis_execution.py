"""Worker-owned execution observations; artifacts remain the completion authority."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base

# UTC conversion makes fixed-duration arithmetic immutable for PostgreSQL indexes.
# This is scheduling metadata derived from observations, never a second state layer.
RECONCILIATION_DUE_SQL = (
    "greatest(timezone('UTC', started_at) + interval '2 minutes', "
    "timezone('UTC', coalesce(checked_at, started_at)) + interval '1 minute')"
)


class AnalysisExecution(Base):
    __tablename__ = "analysis_executions"
    __table_args__ = (
        CheckConstraint(
            "state IN ('running', 'completed', 'failed')", name="analysis_execution_state"
        ),
        CheckConstraint("generation >= 0", name="analysis_execution_generation"),
        CheckConstraint(
            "failure_category IS NULL OR failure_category IN "
            "('transient','timeout','canceled','terminated','invalid','security','stale','unknown')",
            name="analysis_execution_failure",
        ),
        CheckConstraint("source_revision > 0", name="analysis_execution_revision"),
        Index("analysis_execution_source", "asset_id", "source_revision", "stage", "started_at"),
        Index(
            "analysis_execution_reconciliation_due",
            text(RECONCILIATION_DUE_SQL),
            "execution_key",
            postgresql_where=text("state = 'running'"),
        ),
    )

    execution_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("content_media_assets.id", ondelete="CASCADE")
    )
    source_revision: Mapped[int] = mapped_column(Integer)
    generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    failure_category: Mapped[str | None] = mapped_column(String(16))
    stage: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
