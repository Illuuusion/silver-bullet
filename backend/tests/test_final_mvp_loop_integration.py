"""Golden product loop: production auth, HTTP actions, real PostgreSQL and Stage 13."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.creator_auth import issue_creator_token
from app.api.routes.decisions import get_view_service
from app.config import Settings, get_settings
from app.content.models import ContentItem, ContentKind, MetricSnapshot
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.main import app
from app.operations.evaluate_decisions import EvaluateCreatorExperiments
from app.social.models import ProviderPayload, ProviderResourceType, SocialPlatform
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


@pytest.mark.integration
@pytest.mark.asyncio
async def test_final_mvp_golden_product_loop(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_migration_db
    creator, account, decision_id, older = await seed_decision(
        db, available_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    foreign_creator, foreign_account, foreign_decision, _ = await seed_decision(db)
    key = Fernet.generate_key().decode()
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        environment="production",
        development_auth_enabled=False,
        creator_auth_key=SecretStr(key),
        database_url=db.url,
        web_origin="https://creator.example",
        pilot_email_allowlist=["pilot@example.com"],
        token_vault_master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        mail_adapter="ses",
        email_sender_address="signin@example.com",
        ses_region="us-east-1",
    )
    monkeypatch.setattr("app.api.creator_auth.get_settings", lambda: settings)
    token = issue_creator_token(creator, settings)
    foreign_token = issue_creator_token(foreign_creator, settings)
    service = GetCreatorDecisionView(db.sessions)

    async def session_dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    # Only the disposable database's clock defaults change. The real HTTP accept
    # still calls canonical disposition and plan services, with immutable inserts.
    intent = older + timedelta(minutes=2)
    async with db.sessions.begin() as session:
        for table, timestamp in (
            ("decision_dispositions", older + timedelta(minutes=1)),
            ("decision_executions", intent),
        ):
            await session.execute(
                text(
                    f"ALTER TABLE {table} ALTER COLUMN available_at "
                    f"SET DEFAULT TIMESTAMPTZ '{timestamp.isoformat()}'"
                )
            )
    headers = {"Authorization": f"Bearer {token}", "X-Social-Account-Id": str(account)}
    app.dependency_overrides[get_view_service] = lambda: service
    app.dependency_overrides[get_session] = session_dependency
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            root = f"/api/v1/decisions/{decision_id}"
            assert (await client.get(root)).status_code == 401
            assert (
                await client.get(root, headers={**headers, "Authorization": "Bearer bad"})
            ).status_code == 401
            expired = (
                Fernet(key.encode())
                .encrypt_at_time(
                    f'{{"audience":"creator-product-v1","creator_id":"{creator}"}}'.encode(),
                    int(datetime.now(UTC).timestamp()) - 3601,
                )
                .decode()
            )
            assert (
                await client.get(root, headers={**headers, "Authorization": f"Bearer {expired}"})
            ).status_code == 401
            assert (
                await client.get(
                    root,
                    headers={
                        "X-Development-Creator-Id": str(creator),
                        "X-Development-Social-Account-Id": str(account),
                    },
                )
            ).status_code == 401
            assert (
                await client.get(
                    root, headers={**headers, "Authorization": f"Bearer {foreign_token}"}
                )
            ).status_code == 404
            assert (
                await client.get(f"/api/v1/decisions/{foreign_decision}", headers=headers)
            ).status_code == 404
            for action in ("accept", "reject", "abandon"):
                assert (
                    await client.post(
                        f"{root}/{action}",
                        headers={**headers, "X-Social-Account-Id": str(foreign_account)},
                    )
                ).status_code == 404
            accounts = await client.get("/api/v1/creator-accounts", headers=headers)
            assert [row["social_account_id"] for row in accounts.json()] == [str(account)]
            initial = await client.get(root, headers=headers)
            assert initial.status_code == 200 and initial.json()["can_accept"]
            assert initial.headers["cache-control"] == "private, no-store"
            accepted = await client.post(f"{root}/accept", headers=headers)
            assert accepted.status_code == 200, accepted.text
            view = accepted.json()
            assert view["disposition"] == "accepted"
            assert [(t["trial_number"], t["condition"], t["presence"]) for t in view["trials"]] == [
                (1, "control", "absent"),
                (2, "treatment", "present"),
                (3, "control", "absent"),
                (4, "treatment", "present"),
            ]
            assert (await client.post(f"{root}/reject", headers=headers)).status_code == 409
            published = intent + timedelta(hours=1)
            ids: list[UUID] = []
            snapshots: list[UUID] = []
            async with db.sessions.begin() as session:
                for number, value in enumerate((0, 20, 10, 30), 1):
                    item = ContentItem(
                        social_account_id=account,
                        platform=SocialPlatform.INSTAGRAM,
                        external_content_id=f"mvp-{number}",
                        kind=ContentKind.SHORT_VIDEO,
                        published_at=published,
                        caption=f"Creator post {number}",
                        raw_payload={},
                        fetched_at=published,
                    )
                    session.add(item)
                    await session.flush()
                    ids.append(item.id)
                    payload = ProviderPayload(
                        platform=SocialPlatform.INSTAGRAM,
                        resource_type=ProviderResourceType.METRICS,
                        social_account_id=account,
                        content_item_id=item.id,
                        external_id=f"mvp-{number}",
                        payload_sha256=str(number) * 64,
                        payload={},
                        fetched_at=published + timedelta(hours=24, minutes=2),
                    )
                    session.add(payload)
                    await session.flush()
                    snapshot = MetricSnapshot(
                        content_item_id=item.id,
                        metric_name="views",
                        metric_value=Decimal(value),
                        observed_at=published + timedelta(hours=24, minutes=1),
                        fetched_at=published + timedelta(hours=24, minutes=2),
                        metric_available_at=published + timedelta(hours=24, minutes=2),
                        provider_payload_id=payload.id,
                    )
                    session.add(snapshot)
                    await session.flush()
                    snapshots.append(snapshot.id)
                for label, item_account, publication, fetched in (
                    ("foreign", foreign_account, published, published),
                    ("old", account, intent - timedelta(seconds=1), published),
                    ("future", account, datetime.now(UTC) + timedelta(days=1), published),
                    ("unavailable", account, published, datetime.now(UTC) + timedelta(days=1)),
                    ("unpublished", account, None, published),
                ):
                    session.add(
                        ContentItem(
                            social_account_id=item_account,
                            platform=SocialPlatform.INSTAGRAM,
                            external_content_id=label,
                            kind=ContentKind.SHORT_VIDEO,
                            published_at=publication,
                            fetched_at=fetched,
                            raw_payload={},
                        )
                    )
            candidates_path = f"{root}/trials/1/candidate-content"
            candidates = await client.get(candidates_path, headers=headers)
            assert candidates.status_code == 200, candidates.text
            assert [item["content_item_id"] for item in candidates.json()["items"]] == [
                str(value) for value in sorted(ids, reverse=True)
            ]
            assert all(
                set(item) == {"content_item_id", "published_at", "platform", "caption"}
                for item in candidates.json()["items"]
            )
            page = (await client.get(f"{candidates_path}?limit=2", headers=headers)).json()
            assert len(page["items"]) == 2 and page["next_offset"] == 2
            assert (
                await client.get(f"{candidates_path}?limit=1000", headers=headers)
            ).status_code == 422
            assert (
                await client.post(
                    f"{root}/trials/10/link-content",
                    headers=headers,
                    json={"content_item_id": str(ids[0])},
                )
            ).status_code == 409
            assert (
                await client.post(
                    f"{root}/trials/1/link-content", headers=headers, content=b"x" * 4097
                )
            ).status_code == 413
            async with db.sessions() as session:
                excluded = (
                    (
                        await session.execute(
                            text(
                                "SELECT id FROM content_items WHERE external_content_id IN "
                                "('foreign', 'old', 'future', 'unavailable', 'unpublished')"
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            for content_id in excluded:
                assert (
                    await client.post(
                        f"{root}/trials/1/link-content",
                        headers=headers,
                        json={"content_item_id": str(content_id)},
                    )
                ).status_code == 409
            before_links = await service.database_now()
            for number, content_id in enumerate(ids, 1):
                linked = await client.post(
                    f"{root}/trials/{number}/link-content",
                    headers=headers,
                    json={"content_item_id": str(content_id)},
                )
                assert linked.status_code == 200, linked.text
                assert linked.json()["linked_trials"] == number
                repeat = await client.post(
                    f"{root}/trials/{number}/link-content",
                    headers=headers,
                    json={"content_item_id": str(content_id)},
                )
                assert repeat.status_code == 200
                if number == 1:
                    assert (
                        await client.post(
                            f"{root}/trials/2/link-content",
                            headers=headers,
                            json={"content_item_id": str(content_id)},
                        )
                    ).status_code == 409
                    assert str(content_id) not in [
                        item["content_item_id"]
                        for item in (
                            await client.get(f"{root}/trials/2/candidate-content", headers=headers)
                        ).json()["items"]
                    ]
            assert (
                await client.post(
                    f"{root}/trials/1/link-content",
                    headers=headers,
                    json={"content_item_id": str(ids[1])},
                )
            ).status_code == 409
            assert (await client.get(candidates_path, headers=headers)).status_code == 409
            historical = await service.detail(decision_id, creator, account, before_links)
            assert historical.linked_trials == 0
            cutoff = await service.database_now()
            assert await EvaluateCreatorExperiments(db.sessions).run(creator, account, cutoff) == 1
            completed = await client.get(root, headers=headers)
            result = completed.json()["outcome"]
            assert result["lifecycle_status"] == "evaluated" and result["descriptive_only"] is True
            assert (
                result["control_median"],
                result["treatment_median"],
                result["difference"],
                result["ratio"],
            ) == ("5.000000", "25.000000", "20.000000", "5")
            assert result["direction"] == "treatment_higher"
            assert set(result["snapshot_ids"]) == {str(value) for value in snapshots}
            assert "causal" in result["message"].lower()
            historical_outcome = (
                await service.detail(decision_id, creator, account, cutoff)
            ).outcome
            assert historical_outcome is not None and historical_outcome.evaluation_id is None
            first_evaluation = result["evaluation_id"]
            # Repeating the historical cutoff delegates to Stage 13's exact
            # idempotent identity; a current unchanged pass skips new artifacts.
            assert await EvaluateCreatorExperiments(db.sessions).run(creator, account, cutoff) == 1
            assert (await client.get(root, headers=headers)).json()["outcome"][
                "evaluation_id"
            ] == first_evaluation
            assert (
                await EvaluateCreatorExperiments(db.sessions).run(
                    creator, account, await service.database_now()
                )
                == 0
            )
            # A newly available, earlier eligible observation causes a new
            # append-only evaluation. Old evaluations retain their exact sources.
            fresh_availability = await service.database_now()
            async with db.sessions.begin() as session:
                payload = ProviderPayload(
                    platform=SocialPlatform.INSTAGRAM,
                    resource_type=ProviderResourceType.METRICS,
                    external_id="mvp-later",
                    social_account_id=account,
                    content_item_id=ids[0],
                    payload_sha256="a" * 64,
                    payload={},
                    fetched_at=fresh_availability,
                )
                session.add(payload)
                await session.flush()
                session.add(
                    MetricSnapshot(
                        content_item_id=ids[0],
                        provider_payload_id=payload.id,
                        metric_name="views",
                        metric_value=Decimal(2),
                        observed_at=published + timedelta(hours=24),
                        fetched_at=fresh_availability,
                        metric_available_at=fresh_availability,
                    )
                )
            later_cutoff = await service.database_now()
            assert (
                await EvaluateCreatorExperiments(db.sessions).run(creator, account, later_cutoff)
                == 1
            )
            assert (await client.get(root, headers=headers)).json()["outcome"][
                "evaluation_id"
            ] != first_evaluation
            assert (await client.get(root, headers=headers)).json()["outcome"][
                "control_median"
            ] == "6.000000"
            assert (await client.get("/health")).json() == {"status": "ok"}
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_mvp_linkage_scope_terminal_protocol_and_global_reuse(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from app.decision.decision import DecisionStatus

    db = isolated_migration_db
    creator, account, first, older = await seed_decision(db)
    generic_creator, generic_account, generic, _ = await seed_decision(
        db, DecisionStatus.GENERIC_IDEATION
    )
    abstain_creator, abstain_account, abstain, _ = await seed_decision(db, DecisionStatus.ABSTAIN)
    key = Fernet.generate_key().decode()
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        creator_auth_key=SecretStr(key),
        environment="production",
        development_auth_enabled=False,
        web_origin="https://creator.example",
        database_url=db.url,
        pilot_email_allowlist=["pilot@example.com"],
        token_vault_master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        mail_adapter="ses",
        email_sender_address="signin@example.com",
        ses_region="us-east-1",
    )
    monkeypatch.setattr("app.api.creator_auth.get_settings", lambda: settings)
    service = GetCreatorDecisionView(db.sessions)

    async def session_dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    # Three upstream canonical Decisions in the same account; downstream rows
    # are created exclusively by the HTTP product commands.
    from uuid import uuid4

    from app.social.models import SocialAccount

    second, rejected, alternate = uuid4(), uuid4(), uuid4()
    async with db.sessions.begin() as session:
        for new_id in (second, rejected):
            await session.execute(
                text("""
                INSERT INTO decisions
                (decision_id, creator_id, social_account_id, context_fingerprint,
                 decision_schema_version, status, context_json, model_context_json,
                 output_json, producer_json, generated_at, attempt_count, available_at)
                SELECT :new, creator_id, social_account_id, context_fingerprint,
                       decision_schema_version, status, context_json, model_context_json,
                       output_json, producer_json, generated_at, attempt_count, available_at
                FROM decisions WHERE decision_id = :old
            """),
                {"new": new_id, "old": first},
            )
        session.add(
            SocialAccount(
                id=alternate,
                creator_id=creator,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(alternate),
                raw_payload={},
                fetched_at=older,
            )
        )
        await session.flush()
        item = ContentItem(
            social_account_id=account,
            platform=SocialPlatform.INSTAGRAM,
            external_content_id="reuse",
            kind=ContentKind.SHORT_VIDEO,
            published_at=None,
            fetched_at=older,
            raw_payload={},
        )
        foreign_account_item = ContentItem(
            social_account_id=alternate,
            platform=SocialPlatform.INSTAGRAM,
            external_content_id="alternate",
            kind=ContentKind.SHORT_VIDEO,
            published_at=None,
            fetched_at=older,
            raw_payload={},
        )
        session.add_all([item, foreign_account_item])
        await session.flush()
        item_id, foreign_item_id = item.id, foreign_account_item.id
    headers = {
        "Authorization": f"Bearer {issue_creator_token(creator, settings)}",
        "X-Social-Account-Id": str(account),
    }
    app.dependency_overrides[get_view_service] = lambda: service
    app.dependency_overrides[get_session] = session_dependency
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            prefix = "/api/v1/decisions"
            accounts = (await client.get("/api/v1/creator-accounts", headers=headers)).json()
            assert [row["social_account_id"] for row in accounts] == [
                str(value) for value in sorted((account, alternate))
            ]
            assert (
                await client.get(
                    f"{prefix}/{first}", headers={"Authorization": headers["Authorization"]}
                )
            ).status_code == 400
            assert (
                await client.get(
                    f"{prefix}/{first}", headers={**headers, "X-Social-Account-Id": str(alternate)}
                )
            ).status_code == 404
            assert (
                await client.post(f"{prefix}/{first}/accept", headers=headers)
            ).status_code == 200
            assert (
                await client.post(f"{prefix}/{second}/accept", headers=headers)
            ).status_code == 200
            assert (
                await client.post(f"{prefix}/{rejected}/reject", headers=headers)
            ).status_code == 200
            published = await service.database_now()
            async with db.sessions.begin() as session:
                await session.execute(
                    text("UPDATE content_items SET published_at = :published WHERE id IN (:a, :b)"),
                    {"published": published, "a": item_id, "b": foreign_item_id},
                )
            for decision_id in (first, second):
                assert (
                    await client.post(
                        f"{prefix}/{decision_id}/trials/1/link-content",
                        headers=headers,
                        json={"content_item_id": str(foreign_item_id)},
                    )
                ).status_code == 409
            responses = await asyncio.gather(
                *(
                    client.post(
                        f"{prefix}/{decision_id}/trials/1/link-content",
                        headers=headers,
                        json={"content_item_id": str(item_id)},
                    )
                    for decision_id in (first, second)
                )
            )
            assert sorted(response.status_code for response in responses) == [200, 409]
            assert (
                await client.post(
                    f"{prefix}/{rejected}/trials/1/link-content",
                    headers=headers,
                    json={"content_item_id": str(item_id)},
                )
            ).status_code == 409
            for owner, owned_account, decision_id in (
                (generic_creator, generic_account, generic),
                (abstain_creator, abstain_account, abstain),
            ):
                scope = {
                    "Authorization": f"Bearer {issue_creator_token(owner, settings)}",
                    "X-Social-Account-Id": str(owned_account),
                }
                assert (
                    await client.get(
                        f"{prefix}/{decision_id}/trials/1/candidate-content", headers=scope
                    )
                ).status_code == 409
                assert (
                    await client.post(
                        f"{prefix}/{decision_id}/trials/1/link-content",
                        headers=scope,
                        json={"content_item_id": str(item_id)},
                    )
                ).status_code == 409
            abandoned = await asyncio.gather(
                *(client.post(f"{prefix}/{first}/abandon", headers=headers) for _ in range(2))
            )
            assert all(response.status_code == 200 for response in abandoned)
            assert abandoned[0].json()["execution_protocol"]["status"] == "abandoned"
            assert (
                await client.get(f"{prefix}/{first}/trials/2/candidate-content", headers=headers)
            ).status_code == 409
            assert (
                await client.post(
                    f"{prefix}/{first}/trials/2/link-content",
                    headers=headers,
                    json={"content_item_id": str(item_id)},
                )
            ).status_code == 409
    finally:
        app.dependency_overrides.clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_mvp_selector_and_link_reject_corrupt_kind_or_platform(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.decision.outcome import DispositionStatus
    from app.infrastructure.persistence.creator_decision_views import CreatorDecisionConflict

    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db)
    service = GetCreatorDecisionView(db.sessions)
    await service.dispose(
        decision, creator, account, DispositionStatus.ACCEPTED, await service.database_now()
    )
    published = await service.database_now()
    async with db.sessions.begin() as session:
        # Only this disposable database is deliberately corrupted to prove both
        # application boundaries reject bad imported state independently of SQL
        # CHECK constraints. Production constraints/migrations stay untouched.
        for constraint in (
            "ck_content_items_content_item_platform",
            "ck_content_items_content_item_kind",
        ):
            await session.execute(text(f'ALTER TABLE content_items DROP CONSTRAINT "{constraint}"'))
        ids: list[UUID] = []
        for platform, kind in (("other_provider", "short_video"), ("instagram", "image")):
            from uuid import uuid4

            content_id = uuid4()
            ids.append(content_id)
            await session.execute(
                text("""
                INSERT INTO content_items
                (id, social_account_id, platform, kind, external_content_id,
                 published_at, fetched_at, raw_payload)
                VALUES (:id, :account, :platform, :kind, :external, :published, :published, '{}')
            """),
                dict(
                    id=content_id,
                    account=account,
                    platform=platform,
                    kind=kind,
                    external=str(content_id),
                    published=published,
                ),
            )
    now = await service.database_now()
    assert (await service.candidates(decision, 1, creator, account, now)).items == ()
    for content_id in ids:
        with pytest.raises(CreatorDecisionConflict, match="cannot be linked"):
            await service.link_content(decision, 1, content_id, creator, account, now)
