"""Append-only Decision artifact storage; exact canonical context and output bytes."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.decision.context import DecisionContextV1
from app.decision.decision import (
    DecisionInsertV1,
    DecisionOutputV1,
    DecisionV1,
    Producer,
    validate_decision,
)
from app.decision.generate import output_bytes
from app.decision.wire import model_context_json
from app.infrastructure.database import Base, SessionLocal


class DecisionRow(Base):
    __tablename__ = "decisions"

    decision_id: Mapped[UUID] = mapped_column(primary_key=True)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id"), nullable=False)
    social_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("social_accounts.id"), nullable=False
    )
    context_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    decision_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(48), nullable=False)
    context_json: Mapped[str] = mapped_column(Text, nullable=False)
    model_context_json: Mapped[str] = mapped_column(Text, nullable=False)
    output_json: Mapped[str] = mapped_column(Text, nullable=False)
    producer_json: Mapped[str] = mapped_column(Text, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()"), nullable=False
    )


class SqlAlchemyDecisionRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = sessions

    async def insert(self, decision: DecisionInsertV1) -> DecisionV1:
        async with self._sessions.begin() as session:
            return await self.insert_in_session(session, decision)

    async def insert_in_session(
        self, session: AsyncSession, decision: DecisionInsertV1
    ) -> DecisionV1:
        """Same Stage 12 validation, with a caller-owned short transaction."""
        context = DecisionContextV1.model_validate_json(decision.context_json)
        if decision.context_json != context.canonical_json().decode("utf-8"):
            raise ValueError("DecisionContext JSON is not canonical")
        if decision.model_context_json != model_context_json(context):
            raise ValueError("model-facing context JSON differs from sealed context")
        validate_decision(context, decision.output)
        if (
            context.creator_scope.creator_id != decision.creator_id
            or context.creator_scope.social_account_id != decision.social_account_id
        ):
            raise ValueError("Decision scope mismatch")
        row = DecisionRow(
            decision_id=decision.decision_id,
            creator_id=decision.creator_id,
            social_account_id=decision.social_account_id,
            context_fingerprint=context.context_fingerprint,
            decision_schema_version=decision.output.schema_version,
            status=decision.output.status.value,
            context_json=decision.context_json,
            model_context_json=decision.model_context_json,
            output_json=output_bytes(decision.output).decode("utf-8"),
            producer_json=decision.producer.model_dump_json(),
            generated_at=decision.generated_at,
            attempt_count=decision.attempt_count,
        )
        session.add(row)
        await session.flush()
        return DecisionV1.model_validate(
            {**decision.model_dump(mode="python"), "available_at": row.available_at}
        )

    async def get(self, decision_id: UUID) -> DecisionV1 | None:
        async with self._sessions() as session:
            row = await session.scalar(
                select(DecisionRow).where(DecisionRow.decision_id == decision_id)
            )
        if row is None:
            return None
        context = DecisionContextV1.model_validate_json(row.context_json)
        if (
            row.context_json != context.canonical_json().decode("utf-8")
            or row.context_fingerprint != context.context_fingerprint
            or row.model_context_json != model_context_json(context)
        ):
            raise ValueError("stored DecisionContext provenance mismatch")
        decision = DecisionV1(
            decision_id=row.decision_id,
            generated_at=row.generated_at,
            available_at=row.available_at,
            creator_id=row.creator_id,
            social_account_id=row.social_account_id,
            context_json=row.context_json,
            model_context_json=row.model_context_json,
            output=DecisionOutputV1.model_validate_json(row.output_json),
            producer=Producer.model_validate_json(row.producer_json),
            attempt_count=row.attempt_count,
        )
        if (
            row.status != decision.output.status.value
            or row.decision_schema_version != decision.output.schema_version
        ):
            raise ValueError("stored Decision output columns mismatch")
        validate_decision(context, decision.output)
        return decision
