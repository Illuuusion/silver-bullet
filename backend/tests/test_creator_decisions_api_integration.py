"""Real PostgreSQL creator scope, selector, and terminal action contracts."""

import asyncio
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.api.creator_auth import get_creator_id
from app.api.routes.decisions import get_view_service
from app.decision.decision import DecisionStatus
from app.decision.outcome import DispositionStatus, OutcomeStatus, ProtocolStatus
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.infrastructure.persistence.decision_outcomes import DecisionOutcomeService
from app.main import app
from test_decision_outcome_integration import _api_session  # pyright: ignore[reportPrivateUsage]
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_creator_decision_api_scope_selector_actions_and_history(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, older_id, older = await seed_decision(db)
    service = GetCreatorDecisionView(db.sessions)
    no_decision = await service.current(uuid4(), account, datetime.now(UTC))
    assert no_decision.state == "no_decision" and no_decision.decision is None
    assert (await service.current(creator, uuid4(), datetime.now(UTC))).state == "no_decision"
    assert (await service.current(creator, account, datetime.now(UTC))).decision is not None
    generic_creator, generic_account, generic_id, _ = await seed_decision(
        db, DecisionStatus.GENERIC_IDEATION
    )
    generic_current = await service.current(generic_creator, generic_account, datetime.now(UTC))
    assert generic_current.decision is not None
    assert generic_current.decision.decision_id == generic_id
    assert generic_current.decision.canonical_status == DecisionStatus.GENERIC_IDEATION

    newer_id = uuid4()
    concurrent_id = uuid4()
    async with db.sessions.begin() as session:
        await session.execute(
            text("""
            INSERT INTO decisions
            (decision_id, creator_id, social_account_id, context_fingerprint,
             decision_schema_version, status, context_json, model_context_json,
             output_json, producer_json, generated_at, attempt_count, available_at)
            SELECT :new_id, creator_id, social_account_id, context_fingerprint,
                   decision_schema_version, status, context_json, model_context_json,
                   output_json, producer_json, generated_at, attempt_count, :available_at
            FROM decisions WHERE decision_id = :old_id
        """),
            dict(new_id=newer_id, old_id=older_id, available_at=older + timedelta(days=1)),
        )
        await session.execute(
            text("""
            INSERT INTO decisions
            (decision_id, creator_id, social_account_id, context_fingerprint,
             decision_schema_version, status, context_json, model_context_json,
             output_json, producer_json, generated_at, attempt_count, available_at)
            SELECT :new_id, creator_id, social_account_id, context_fingerprint,
                   decision_schema_version, status, context_json, model_context_json,
                   output_json, producer_json, generated_at, attempt_count, :available_at
            FROM decisions WHERE decision_id = :old_id
        """),
            dict(new_id=concurrent_id, old_id=older_id, available_at=older - timedelta(days=1)),
        )
    early = await service.current(creator, account, older + timedelta(hours=12))
    later = await service.current(creator, account, datetime.now(UTC))
    assert early.decision is not None and early.decision.decision_id == older_id
    assert later.decision is not None and later.decision.decision_id == newer_id

    # Simulate a request that committed ACCEPTED but stopped before plan creation.
    await DecisionOutcomeService(db.sessions).record_disposition(
        concurrent_id, creator, account, DispositionStatus.ACCEPTED
    )

    app.dependency_overrides[get_creator_id] = lambda: creator
    app.dependency_overrides[get_view_service] = lambda: service
    app.dependency_overrides[get_session] = partial(_api_session, db)
    headers = {"X-Development-Social-Account-Id": str(account)}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            current = await client.get("/api/v1/decisions/current", headers=headers)
            assert current.status_code == 200
            assert current.json()["decision"]["decision_id"] == str(newer_id)
            empty = await client.get(
                "/api/v1/decisions/current",
                headers={"X-Development-Social-Account-Id": str(uuid4())},
            )
            assert empty.status_code == 404
            historical = await client.get(f"/api/v1/decisions/{older_id}", headers=headers)
            assert historical.status_code == 200
            assert historical.json()["decision_id"] == str(older_id)
            assert historical.json()["can_accept"]
            foreign = await client.get(
                f"/api/v1/decisions/{older_id}",
                headers={"X-Development-Social-Account-Id": str(uuid4())},
            )
            assert foreign.status_code == 404
            other_creator = await client.get(
                f"/api/v1/decisions/{generic_id}",
                headers={"X-Development-Social-Account-Id": str(generic_account)},
            )
            assert other_creator.status_code == 404
            foreign_action = await client.post(
                f"/api/v1/decisions/{older_id}/accept",
                headers={"X-Development-Social-Account-Id": str(uuid4())},
            )
            assert foreign_action.status_code == 404
            foreign_reject = await client.post(
                f"/api/v1/decisions/{older_id}/reject",
                headers={"X-Development-Social-Account-Id": str(uuid4())},
            )
            assert foreign_reject.status_code == 404
            async with db.sessions() as session:
                assert (
                    await session.scalar(
                        text("SELECT count(*) FROM decision_dispositions WHERE decision_id = :id"),
                        {"id": older_id},
                    )
                    == 0
                )

            accepted = await client.post(f"/api/v1/decisions/{older_id}/accept", headers=headers)
            assert accepted.status_code == 200, accepted.text
            body = accepted.json()
            assert body["disposition"] == "accepted"
            assert body["outcome"]["lifecycle_status"] == "pending_publication"
            assert [trial["condition"] for trial in body["trials"]] == [
                "control",
                "treatment",
                "control",
                "treatment",
            ]
            repeated = await client.post(f"/api/v1/decisions/{older_id}/accept", headers=headers)
            assert repeated.status_code == 200
            assert repeated.json()["execution_id"] == body["execution_id"]
            conflict = await client.post(f"/api/v1/decisions/{older_id}/reject", headers=headers)
            assert conflict.status_code == 409
            rejected = await client.post(f"/api/v1/decisions/{newer_id}/reject", headers=headers)
            assert rejected.status_code == 200
            assert rejected.json()["disposition"] == "rejected"
            assert rejected.json()["execution_id"] is None
            assert (
                await client.post(f"/api/v1/decisions/{newer_id}/accept", headers=headers)
            ).status_code == 409
            concurrent = await asyncio.gather(
                client.post(f"/api/v1/decisions/{concurrent_id}/accept", headers=headers),
                client.post(f"/api/v1/decisions/{concurrent_id}/accept", headers=headers),
            )
            assert all(response.status_code == 200 for response in concurrent)
            assert len({response.json()["execution_id"] for response in concurrent}) == 1
    finally:
        app.dependency_overrides.clear()

    async with db.sessions() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM decision_executions WHERE decision_id = :id"),
                {"id": older_id},
            )
            == 1
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM decision_executions WHERE decision_id = :id"),
                {"id": newer_id},
            )
            == 0
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM decision_executions WHERE decision_id = :id"),
                {"id": concurrent_id},
            )
            == 1
        )

    # Two immutable Stage 13 evaluations of the same execution. Availability,
    # rather than transaction-start created_at, selects the historical view.
    outcomes = DecisionOutcomeService(db.sessions)
    await outcomes.record_deviation(
        UUID(body["execution_id"]), creator, ProtocolStatus.DEVIATED, "fixture deviation"
    )
    async with db.sessions() as session:
        first_cutoff = await session.scalar(text("SELECT clock_timestamp()"))
    assert first_cutoff is not None
    first = await outcomes.evaluate(older_id, first_cutoff)
    async with db.sessions() as session:
        second_cutoff = await session.scalar(text("SELECT clock_timestamp()"))
    assert second_cutoff is not None
    second = await outcomes.evaluate(older_id, second_cutoff)
    assert first.lifecycle_status == OutcomeStatus.NOT_EVALUABLE
    assert first.available_at is not None and second.available_at is not None
    assert first.evaluation_id != second.evaluation_id
    at_first = await service.detail(older_id, creator, account, first.available_at)
    at_second = await service.detail(older_id, creator, account, second.available_at)
    assert at_first.outcome is not None and at_first.outcome.evaluation_id == first.evaluation_id
    assert at_second.outcome is not None and at_second.outcome.evaluation_id == second.evaluation_id
