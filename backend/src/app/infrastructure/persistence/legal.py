"""Immutable legal releases and minimal evidence, in the caller's transaction."""

import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, String, Text, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.identity.contracts import AuthenticationFailed
from app.identity.legal import ConsentAction, DocumentReference, LegalAcceptance, LegalUnavailable
from app.identity.models import User, UserSession
from app.infrastructure.database import Base


class LegalDocument(Base):
    __tablename__ = "legal_documents"
    document_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[str] = mapped_column(String(64), primary_key=True)
    language: Mapped[str] = mapped_column(String(2), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="draft")


class LegalEvidence(Base):
    __tablename__ = "legal_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id", "version", "language"],
            ["legal_documents.document_id", "legal_documents.version", "legal_documents.language"],
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    document_id: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(64))
    language: Mapped[str] = mapped_column(String(2))
    action: Mapped[str] = mapped_column(String(16))
    method: Mapped[str] = mapped_column(String(32))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


def draft_documents(*, archived: bool = False) -> list[dict[str, object]]:
    """Bundled review copies are available without a DB or authentication."""
    value: list[dict[str, object]] = json.loads(
        Path(__file__)
        .with_name("legal-drafts-archive.json" if archived else "legal-drafts.json")
        .read_text(encoding="utf-8")
    )
    return value


def projection(row: LegalDocument) -> dict[str, object]:
    if sha256(row.content.encode("utf-8")).hexdigest() != row.sha256:
        raise LegalUnavailable
    return {
        name: getattr(row, name)
        for name in (
            "document_id",
            "version",
            "language",
            "kind",
            "title",
            "content",
            "sha256",
            "effective_at",
            "status",
        )
    }


async def active_documents(session: AsyncSession) -> list[LegalDocument]:
    return list(
        (
            await session.scalars(
                select(LegalDocument)
                .where(
                    LegalDocument.status == "active",
                    LegalDocument.effective_at <= func.clock_timestamp(),
                )
                .order_by(LegalDocument.document_id, LegalDocument.language)
                .with_for_update()
            )
        ).all()
    )


async def lock_release(session: AsyncSession) -> None:
    # Release activation and confirmation take the same transaction lock.
    await session.execute(text("SELECT pg_advisory_xact_lock(537526111062026)"))


def matches(row: LegalDocument, ref: DocumentReference) -> bool:
    return (
        all(
            getattr(row, name) == getattr(ref, name)
            for name in ("document_id", "version", "language", "sha256")
        )
        and projection(row)["sha256"] == ref.sha256
    )


async def validate_acceptance(session: AsyncSession, proof: LegalAcceptance | None) -> None:
    await lock_release(session)
    if proof is None or not proof.accepted or not proof.privacy_acknowledged:
        raise LegalUnavailable
    rows = await active_documents(session)
    if not any(r.kind == "agreement" and matches(r, proof.agreement) for r in rows):
        raise LegalUnavailable
    if not any(r.kind == "privacy" and matches(r, proof.privacy) for r in rows):
        raise LegalUnavailable


async def append_evidence(
    session: AsyncSession, user_id: UUID, ref: DocumentReference, action: str, method: str
) -> None:
    # The user lock serializes duplicate confirmations and grant/withdraw transitions.
    await session.scalar(select(User.id).where(User.id == user_id).with_for_update())
    latest = await session.scalar(
        select(LegalEvidence)
        .where(
            LegalEvidence.user_id == user_id,
            LegalEvidence.document_id == ref.document_id,
            LegalEvidence.version == ref.version,
            LegalEvidence.language == ref.language,
        )
        .order_by(LegalEvidence.occurred_at.desc(), LegalEvidence.id.desc())
        .limit(1)
    )
    if latest is None or latest.action != action:
        session.add(
            LegalEvidence(
                user_id=user_id,
                document_id=ref.document_id,
                version=ref.version,
                language=ref.language,
                action=action,
                method=method,
            )
        )
        await session.flush()


async def accept(session: AsyncSession, user_id: UUID, proof: LegalAcceptance, method: str) -> None:
    await session.scalar(select(User.id).where(User.id == user_id).with_for_update())
    await validate_acceptance(session, proof)
    await append_evidence(session, user_id, proof.agreement, "accepted", method)
    await append_evidence(session, user_id, proof.privacy, "acknowledged", method)


async def has_current_agreement(session: AsyncSession, user_id: UUID) -> bool:
    for kind, action in (("agreement", "accepted"), ("privacy", "acknowledged")):
        if (
            await session.scalar(
                select(LegalEvidence.id)
                .join(LegalDocument)
                .where(
                    LegalEvidence.user_id == user_id,
                    LegalEvidence.action == action,
                    LegalDocument.kind == kind,
                    LegalDocument.status == "active",
                    LegalDocument.effective_at <= func.clock_timestamp(),
                )
                .limit(1)
            )
            is None
        ):
            return False
    return True


async def change_consent(session: AsyncSession, user_id: UUID, body: ConsentAction) -> None:
    await session.scalar(select(User.id).where(User.id == user_id).with_for_update())
    await lock_release(session)
    ref = body.document
    row = await session.get(LegalDocument, (ref.document_id, ref.version, ref.language))
    if row is None or row.kind != "consent" or not matches(row, ref):
        raise LegalUnavailable
    if body.action == "granted" and row not in await active_documents(session):
        raise LegalUnavailable
    latest = await session.scalar(
        select(LegalEvidence)
        .where(
            LegalEvidence.user_id == user_id,
            LegalEvidence.document_id == ref.document_id,
            LegalEvidence.action.in_(["granted", "withdrawn"]),
        )
        .order_by(LegalEvidence.occurred_at.desc(), LegalEvidence.id.desc())
        .limit(1)
    )
    if body.action == "withdrawn" and (
        latest is None or latest.version != ref.version or latest.language != ref.language
    ):
        raise LegalUnavailable
    await append_evidence(session, user_id, ref, body.action, "account_consent")


async def authorize_confirmation(session: AsyncSession, user_id: UUID, session_id: UUID) -> None:
    """Recheck under the same User lock as logout-all and disabling an account."""
    user = await session.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    current = await session.scalar(
        select(UserSession.id)
        .where(
            UserSession.id == session_id,
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > func.clock_timestamp(),
        )
        .with_for_update()
    )
    if user is None or user.status != "active" or current is None:
        raise AuthenticationFailed
