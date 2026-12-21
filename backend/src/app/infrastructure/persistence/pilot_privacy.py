"""Offline, fail-closed privacy lifecycle for the isolated synthetic pilot only."""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.identity.security import aware_now
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.pilot_access import valid_handle


class PilotPrivacyRefused(ValueError):
    """Scope, provenance or dependency mismatch; no partial deletion is permitted."""


async def _no_other_dependents(
    session: AsyncSession, table: str, identifier: UUID, allowed: frozenset[str]
) -> None:
    # Examine actual database FKs, including future modules; never cascade-delete
    # unknown evidence. Catalog identifiers are quoted, never supplied by a caller.
    current_schema = await session.scalar(text("SELECT current_schema()"))
    references = (
        await session.execute(
            text("""SELECT DISTINCT n.nspname, r.relname, a.attname
            FROM pg_constraint c JOIN pg_class r ON r.oid=c.conrelid
            JOIN pg_namespace n ON n.oid=r.relnamespace
            JOIN LATERAL generate_subscripts(c.conkey, 1) k(i) ON true
            JOIN pg_attribute a ON a.attrelid=r.oid AND a.attnum=c.conkey[k.i]
            JOIN pg_attribute target ON target.attrelid=c.confrelid
              AND target.attnum=c.confkey[k.i] AND target.attname='id'
            WHERE c.contype='f' AND c.confrelid=to_regclass(:target)"""),
            {"target": table},
        )
    ).all()
    quote = session.bind.dialect.identifier_preparer.quote_identifier if session.bind else None
    assert quote is not None
    for schema, dependent, column in references:
        if schema == current_schema and dependent in allowed:
            continue
        found = await session.scalar(
            text(
                f"SELECT EXISTS(SELECT 1 FROM {quote(schema)}.{quote(dependent)} "
                f"WHERE {quote(column)}=:identifier)"
            ),
            {"identifier": identifier},
        )
        if found:
            raise PilotPrivacyRefused("Unsupported dependent records; manual review required")


class PilotPrivacy:
    """No HTTP route. Caller verifies the tester request and stops runtime writers."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self.sessions = sessions

    async def _scope(self, session: AsyncSession, handle: str, expected_user: UUID) -> UUID:
        if not valid_handle(handle):
            raise PilotPrivacyRefused("Invalid pilot scope")
        user = await session.scalar(
            text("SELECT id FROM users WHERE id=:user FOR UPDATE"), {"user": expected_user}
        )
        admitted = await session.scalar(
            text("SELECT user_id FROM pilot_access WHERE handle=:handle FOR UPDATE"),
            {"handle": handle},
        )
        if user is None or admitted != expected_user:
            raise PilotPrivacyRefused("Pilot identity mismatch")
        creator = await session.scalar(
            text("SELECT id FROM creators WHERE owner_user_id=:user FOR UPDATE"),
            {"user": user},
        )
        if creator is None:
            raise PilotPrivacyRefused("Owned pilot creator required")
        await _no_other_dependents(
            session, "users", user, frozenset({"pilot_access", "user_sessions", "creators"})
        )
        await _no_other_dependents(
            session,
            "creators",
            creator,
            frozenset({"social_accounts", "decisions", "content_briefs"}),
        )
        accounts = (
            (
                await session.execute(
                    text("SELECT * FROM social_accounts WHERE creator_id=:creator FOR UPDATE"),
                    {"creator": creator},
                )
            )
            .mappings()
            .all()
        )
        if len(accounts) != 1:
            raise PilotPrivacyRefused("Exactly one synthetic fixture account required")
        account = accounts[0]
        if (
            account.raw_payload != {"synthetic_pilot": True}
            or account.external_account_id != f"synthetic-pilot-{account.id}"
        ):
            raise PilotPrivacyRefused("Synthetic fixture provenance required")
        await _no_other_dependents(session, "social_accounts", account.id, frozenset({"decisions"}))
        decisions = (
            (
                await session.execute(
                    text("SELECT * FROM decisions WHERE creator_id=:creator FOR UPDATE"),
                    {"creator": creator},
                )
            )
            .mappings()
            .all()
        )
        if len(decisions) != 1 or (
            json.loads(decisions[0].producer_json) != {"provider": "offline-synthetic"}
            or decisions[0].social_account_id != account.id
            or decisions[0].status != "generic_ideation"
        ):
            raise PilotPrivacyRefused("Offline fixture Decision required")
        return creator

    async def export(self, handle: str, expected_user: UUID) -> dict[str, Any]:
        """Explicit authored-field projection; never include authentication material."""
        async with self.sessions.begin() as session:
            creator = await self._scope(session, handle, expected_user)
            profile = (
                (
                    await session.execute(
                        text(
                            "SELECT id, display_name, preferred_language, onboarding_completed_at "
                            "FROM creators WHERE id=:creator"
                        ),
                        {"creator": creator},
                    )
                )
                .mappings()
                .one()
            )
            drafts = (
                (
                    await session.execute(
                        text("""SELECT id, version, status, objective, concept, hook,
                    intended_content_format, creator_context, production_plan, created_at,
                    source_decision_id FROM content_briefs WHERE creator_id=:creator
                    ORDER BY created_at, id"""),
                        {"creator": creator},
                    )
                )
                .mappings()
                .all()
            )
            return {
                "schema": "silver-bullet-pilot-export-v1",
                "exported_at": aware_now(),
                "user_id": expected_user,
                "handle": handle,
                "creator": dict(profile),
                "drafts": [dict(draft) for draft in drafts],
            }

    async def delete(self, handle: str, expected_user: UUID) -> int:
        """Atomic draft deletion + credential erasure, retaining immutable FK anchors."""
        async with self.sessions.begin() as session:
            creator = await self._scope(session, handle, expected_user)
            drafts = (
                (
                    await session.execute(
                        text("SELECT * FROM content_briefs WHERE creator_id=:creator FOR UPDATE"),
                        {"creator": creator},
                    )
                )
                .mappings()
                .all()
            )
            for draft in drafts:
                if (
                    draft.status != "draft"
                    or draft.source_decision_id is None
                    or draft.published_content_item_id is not None
                    or draft.publication_confirmed_at is not None
                    or draft.source_creator_profile_baseline_id is not None
                    or draft.source_outcome_learning_id is not None
                    or draft.source_strategy_proposal_id is not None
                ):
                    raise PilotPrivacyRefused("Only unpublished pilot drafts may be deleted")
                await _no_other_dependents(session, "content_briefs", draft.id, frozenset())
            await session.execute(
                text("UPDATE users SET status='disabled', updated_at=:now WHERE id=:user"),
                {"user": expected_user, "now": aware_now()},
            )
            await session.execute(
                text("DELETE FROM user_sessions WHERE user_id=:user"), {"user": expected_user}
            )
            await session.execute(
                text("DELETE FROM content_briefs WHERE creator_id=:creator"), {"creator": creator}
            )
            await session.execute(
                text("DELETE FROM pilot_access WHERE user_id=:user"), {"user": expected_user}
            )
            await session.execute(
                text(
                    "UPDATE creators SET display_name='Deleted pilot tester', "
                    "preferred_language='en', onboarding_completed_at=NULL WHERE id=:creator"
                ),
                {"creator": creator},
            )
            return len(drafts)

    async def reconcile_deleted(self, handle: str, expected_user: UUID) -> None:
        """Replay an external obligation; accept already-erased anchors only."""
        async with self.sessions.begin() as session:
            admitted = await session.scalar(
                text("SELECT handle FROM pilot_access WHERE user_id=:user"),
                {"user": expected_user},
            )
            if admitted is None:
                intact = await session.scalar(
                    text("""SELECT count(*) FROM users u JOIN creators c
                    ON c.owner_user_id=u.id WHERE u.id=:user AND u.status='disabled'
                    AND c.display_name='Deleted pilot tester' AND c.preferred_language='en'
                    AND c.onboarding_completed_at IS NULL
                    AND NOT EXISTS(SELECT 1 FROM user_sessions s WHERE s.user_id=u.id)
                    AND NOT EXISTS(SELECT 1 FROM content_briefs b WHERE b.creator_id=c.id)"""),
                    {"user": expected_user},
                )
                if intact != 1:
                    raise PilotPrivacyRefused("Missing admission without verified erased anchors")
                return
            if admitted != handle:
                raise PilotPrivacyRefused("Restored obligation identity mismatch")
        await self.delete(handle, expected_user)

    async def quarantine_restored_access(self) -> None:
        """Never reactivate backup credentials; preserve surviving tester drafts."""
        async with self.sessions.begin() as session:
            await session.execute(text("DELETE FROM user_sessions"))
            await session.execute(
                text("""UPDATE pilot_access SET revoked_at=:now, credential_digest=NULL,
                invite_digest=encode(sha256(convert_to(user_id::text, 'UTF8')), 'hex'),
                expires_at=:now"""),
                {"now": aware_now()},
            )
