"""Real disposable PostgreSQL: scoped export, deletion and transactional failure."""

import json
import stat
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.identity.contracts import AuthenticationFailed
from app.infrastructure.persistence.creator_drafts import CreatorDrafts, SaveDraft
from app.infrastructure.persistence.pilot_access import PilotAccess
from app.infrastructure.persistence.pilot_privacy import PilotPrivacy, PilotPrivacyRefused
from app.operations.pilot_privacy import write_private_export
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


async def seed(db: MigrationDatabase, handle: str) -> tuple[UUID, UUID, UUID, str]:
    access = PilotAccess(db.sessions)
    invite = await access.provision(handle)
    issued, code = await access.authenticate(handle, invite, redeem=True)
    assert code
    async with db.sessions() as session:
        creator, account, decision = (
            await session.execute(
                text("""SELECT c.id, a.id, d.decision_id FROM creators c
            JOIN social_accounts a ON a.creator_id=c.id JOIN decisions d ON d.creator_id=c.id
            WHERE c.owner_user_id=:user"""),
                {"user": issued.session.user_id},
            )
        ).one()
    drafts = CreatorDrafts(db.sessions)
    draft = await drafts.use(creator, account, decision)
    await drafts.save(
        creator,
        account,
        draft.id,
        SaveDraft(
            version=1,
            objective="inform",
            concept=f"Private authored {handle}",
            hook="Own text",
            intended_content_format="short_video",
        ),
    )
    return issued.session.user_id, creator, draft.id, code


@pytest.mark.integration
@pytest.mark.asyncio
async def test_scoped_export_delete_and_other_tester_unchanged(
    isolated_migration_db: MigrationDatabase,
    tmp_path: Path,
) -> None:
    db = isolated_migration_db
    a, b = await seed(db, "privacy-a"), await seed(db, "privacy-b")
    privacy = PilotPrivacy(db.sessions)
    before_b = await privacy.export("privacy-b", b[0])
    export = await privacy.export("privacy-a", a[0])
    wire = json.dumps(export, default=str)
    assert "Private authored privacy-a" in wire
    assert "privacy-b" not in wire and str(b[0]) not in wire
    assert all(secret not in wire for secret in (a[3], "digest", "csrf", "invite"))
    path = tmp_path / "export.json"
    write_private_export(path, export)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        write_private_export(path, {"overwrite": True})
    link = tmp_path / "symlink.json"
    link.symlink_to(path)
    with pytest.raises(FileExistsError):
        write_private_export(link, {"overwrite": True})
    assert json.loads(path.read_text())["user_id"] == str(a[0])
    for operation in (privacy.export, privacy.delete):
        with pytest.raises(PilotPrivacyRefused):
            await operation("privacy-a", b[0])
        with pytest.raises(PilotPrivacyRefused):
            await operation("privacy-a", uuid4())
    assert await privacy.delete("privacy-a", a[0]) == 1
    with pytest.raises(AuthenticationFailed):
        await PilotAccess(db.sessions).authenticate("privacy-a", a[3], redeem=False)
    with pytest.raises(PilotPrivacyRefused):
        await privacy.export("privacy-a", a[0])
    async with db.sessions() as session:
        assert (
            await session.scalar(text("SELECT status FROM users WHERE id=:user"), {"user": a[0]})
            == "disabled"
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM user_sessions WHERE user_id=:user"), {"user": a[0]}
            )
            == 0
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM content_briefs WHERE creator_id=:id"), {"id": a[1]}
            )
            == 0
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM decisions WHERE creator_id=:id"), {"id": a[1]}
            )
            == 1
        )
        assert (
            await session.scalar(
                text("SELECT display_name FROM creators WHERE id=:id"), {"id": a[1]}
            )
            == "Deleted pilot tester"
        )
    after_b = await privacy.export("privacy-b", b[0])
    assert {k: v for k, v in before_b.items() if k != "exported_at"} == {
        k: v for k, v in after_b.items() if k != "exported_at"
    }
    assert (await PilotAccess(db.sessions).authenticate("privacy-b", b[3], redeem=False))[0]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_late_database_failure_rolls_back_disable_sessions_and_drafts(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    owner, creator, _, code = await seed(db, "rollback")
    # A failure AFTER DELETE statements proves the transaction, not only validation.
    async with db.sessions.begin() as session:
        await session.execute(
            text("""CREATE FUNCTION reject_privacy_profile() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic injected failure'; END $$""")
        )
        await session.execute(
            text("""CREATE TRIGGER reject_privacy_profile BEFORE UPDATE
        ON creators FOR EACH ROW EXECUTE FUNCTION reject_privacy_profile()""")
        )
    with pytest.raises(DBAPIError, match="synthetic injected failure"):
        await PilotPrivacy(db.sessions).delete("rollback", owner)
    async with db.sessions() as session:
        assert (
            await session.scalar(text("SELECT status FROM users WHERE id=:id"), {"id": owner})
            == "active"
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM content_briefs WHERE creator_id=:id"), {"id": creator}
            )
            == 1
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM user_sessions WHERE user_id=:id"), {"id": owner}
            )
            == 1
        )
    assert (await PilotAccess(db.sessions).authenticate("rollback", code, redeem=False))[0]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_synthetic_provenance_and_unknown_dependency_fail_closed(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    owner, creator, brief, _ = await seed(db, "guarded")
    privacy = PilotPrivacy(db.sessions)
    async with db.sessions.begin() as session:
        await session.execute(
            text("UPDATE social_accounts SET raw_payload='{}' WHERE creator_id=:id"),
            {"id": creator},
        )
    with pytest.raises(PilotPrivacyRefused):
        await privacy.export("guarded", owner)
    with pytest.raises(PilotPrivacyRefused):
        await privacy.delete("guarded", owner)
    async with db.sessions.begin() as session:
        await session.execute(
            text("""UPDATE social_accounts
            SET raw_payload=jsonb_build_object('synthetic_pilot', true) WHERE creator_id=:id"""),
            {"id": creator},
        )
        await session.execute(
            text("""CREATE TABLE synthetic_future_evidence (
        brief_id uuid REFERENCES content_briefs(id) ON DELETE CASCADE, evidence text)""")
        )
        await session.execute(
            text("INSERT INTO synthetic_future_evidence VALUES(:id, 'retain')"), {"id": brief}
        )
    with pytest.raises(PilotPrivacyRefused):
        await privacy.delete("guarded", owner)
    assert len((await privacy.export("guarded", owner))["drafts"]) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cross_schema_same_named_dependency_cannot_bypass_scope(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    owner, creator, _, code = await seed(db, "other-schema")
    async with db.sessions.begin() as session:
        await session.execute(text("CREATE SCHEMA synthetic_other"))
        # Same name as an allowed public table; schema is part of the boundary.
        await session.execute(
            text("""CREATE TABLE synthetic_other.social_accounts (
        creator_id uuid REFERENCES public.creators(id) ON DELETE CASCADE, evidence text)""")
        )
        await session.execute(
            text("""INSERT INTO synthetic_other.social_accounts
        VALUES (:id, 'immutable synthetic evidence')"""),
            {"id": creator},
        )
    privacy = PilotPrivacy(db.sessions)
    with pytest.raises(PilotPrivacyRefused):
        await privacy.delete("other-schema", owner)
    with pytest.raises(PilotPrivacyRefused):
        await privacy.export("other-schema", owner)
    async with db.sessions() as session:
        assert (
            await session.scalar(text("SELECT status FROM users WHERE id=:id"), {"id": owner})
            == "active"
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM content_briefs WHERE creator_id=:id"), {"id": creator}
            )
            == 1
        )
        assert (
            await session.scalar(text("SELECT count(*) FROM synthetic_other.social_accounts")) == 1
        )
    assert (await PilotAccess(db.sessions).authenticate("other-schema", code, redeem=False))[0]
