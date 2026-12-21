"""Idempotent execution markers in PostgreSQL, separate from artifact production."""

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.content.analysis_retry import AnalysisFailure
from app.content.models import ContentMediaAsset
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.workflows.analysis_status import AnalysisStatusInput


class AnalysisStatusActivities:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = sessions

    @activity.defn
    async def record_analysis_execution(self, data: AnalysisStatusInput) -> None:
        if data.state not in {"running", "completed", "failed"} or data.stage not in {
            "acquisition",
            "video",
            "audio",
            "transcript",
            "ocr",
        }:
            raise ValueError("Invalid analysis observation")
        async with self._sessions.begin() as session:
            if data.failure_category is not None:
                AnalysisFailure(data.failure_category)
            if data.generation < 0:
                raise ValueError("Invalid generation")
            if data.generation and data.state == "running":
                asset = await session.get(ContentMediaAsset, data.asset_id)
                current = (
                    None
                    if asset is None
                    else await session.scalar(
                        select(ContentMediaAsset.id)
                        .where(
                            ContentMediaAsset.content_item_id == asset.content_item_id,
                            ContentMediaAsset.media_kind == "video",
                        )
                        .order_by(ContentMediaAsset.created_at.desc(), ContentMediaAsset.id.desc())
                        .limit(1)
                    )
                )
                if (
                    asset is None
                    or current != data.asset_id
                    or asset.source_revision != data.source_revision
                    or (data.source_sha256 is not None and asset.sha256 != data.source_sha256)
                ):
                    raise ApplicationError(
                        "Source superseded", type="StaleMediaReferenceError", non_retryable=True
                    )
            revision = await session.scalar(
                select(ContentMediaAsset.source_revision).where(
                    ContentMediaAsset.id == data.asset_id
                )
            )
            if revision is None:
                return
            # Atomic upsert handles overlapping delivery after acknowledgement loss.
            # Terminal updates never overwrite the source frozen by the first start.
            statement = insert(AnalysisExecution).values(
                execution_key=data.execution_key,
                asset_id=data.asset_id,
                source_revision=data.source_revision or revision,
                stage=data.stage,
                generation=data.generation,
                failure_category=data.failure_category,
                state=data.state,
                finished_at=func.clock_timestamp() if data.state != "running" else None,
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[AnalysisExecution.execution_key],
                    set_={
                        "state": statement.excluded.state,
                        "finished_at": statement.excluded.finished_at,
                        "failure_category": statement.excluded.failure_category,
                    },
                    where=(AnalysisExecution.state == "running")
                    & (statement.excluded.state != "running"),
                )
            )
