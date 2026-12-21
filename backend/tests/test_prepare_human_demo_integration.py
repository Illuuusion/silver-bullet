"""Real canonical evidence, API acceptance, operator publications and API links."""

import json
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.creator_auth import issue_creator_token
from app.api.routes.decisions import get_view_service
from app.config import Settings
from app.content.models import ComparablePerformanceEvidence, ContentItem, MetricSnapshot
from app.decision.build_context import BuildDecisionContext
from app.decision.context import DecisionContextV1, RoutingStatus
from app.decision.decision import Producer, validate_decision
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.infrastructure.persistence.decision_context import SqlAlchemyDecisionContextReadRepository
from app.infrastructure.persistence.decisions import DecisionRow, SqlAlchemyDecisionRepository
from app.main import app
from app.operations.prepare_human_demo import (
    ACCEPT_FIRST,
    DEMO_ACCOUNT_ID,
    DEMO_CREATOR_ID,
    DEMO_VERSION,
    PrepareHumanDemo,
)
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


@pytest.fixture(autouse=True)
def local_mock_model_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # ContextProvider ниже заменяет inference; Settings описывает разрешённый профиль.
    monkeypatch.setenv("APP_LLM_PROVIDER", "ollama")


class ContextProvider:
    """Test transport only: derive a valid output from the real model-facing context."""

    producer = Producer(provider="fixture", model="human-demo-test", runtime="fixture")

    def __init__(self, *, abstain: bool = False, routing_mismatch: bool = False) -> None:
        self.calls = 0
        self.abstain = abstain
        self.routing_mismatch = routing_mismatch

    async def generate(self, context_json: str, repair_error: str | None = None) -> str:
        self.calls += 1
        context = json.loads(context_json)
        evidence = context["performance_evidence"][0]
        assert context["routing_status"] == "weak_evidence_experiment"
        if self.routing_mismatch and self.calls == 1:
            return json.dumps(
                {
                    "schema_version": 1,
                    "context_fingerprint": context["context_fingerprint"],
                    "status": "generic_ideation",
                    "context_bounds": context["required_context_bounds"],
                    "generic_idea": {
                        "concept": "explain_a_common_process",
                        "objective": "inform",
                        "non_personalized": True,
                    },
                    "observations": [],
                    "interpretations": [],
                    "uncertainties": [],
                    "experiment_proposal": None,
                    "optional_content_brief": None,
                    "abstention_reason": None,
                }
            )
        if self.routing_mismatch:
            assert (
                repair_error is not None
                and "Valid statuses are weak_evidence_experiment" in repair_error
            )
        return json.dumps(
            {
                "schema_version": 1,
                "context_fingerprint": context["context_fingerprint"],
                "status": "abstain" if self.abstain else "weak_evidence_experiment",
                "context_bounds": context["required_context_bounds"],
                "generic_idea": None,
                "observations": [],
                "interpretations": [],
                "uncertainties": [{"kind": "limited_evidence"}, {"kind": "missing_evidence"}],
                "experiment_proposal": None
                if self.abstain
                else {
                    "variable": "hook_presence",
                    "control_condition": "absent",
                    "treatment_condition": "present",
                    "success_measure": {"metric": "views", "horizon": "24h"},
                    "trial_count": 2,
                    "review_rule": "after_all_trials_reach_horizon",
                    "evidence_refs": [evidence["ref"]],
                    "rationale_kind": "performance_comparison",
                    "limitations": ["limited_evidence", "missing_evidence"],
                },
                "optional_content_brief": None,
                "abstention_reason": "insufficient_evidence" if self.abstain else None,
            }
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_phase_canonical_loop(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url=db.url,
        development_auth_enabled=False,
        creator_auth_key=SecretStr(Fernet.generate_key().decode()),
    )
    provider = ContextProvider(routing_mismatch=True)
    operator = PrepareHumanDemo(settings, db.sessions, provider)
    views = GetCreatorDecisionView(db.sessions)
    with pytest.raises(ValueError, match=ACCEPT_FIRST):
        await operator.run("publications")
    first = await operator.run("decision")
    assert "OPEN WEB AND ACCEPT" in first
    assert await operator.run("decision") == first
    assert provider.calls == 2
    async with db.sessions() as session:
        row = await session.scalar(select(DecisionRow))
        assert row is not None
        decision_id = row.decision_id
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 6
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 6
        evidence = await session.scalar(select(ComparablePerformanceEvidence))
        assert evidence is not None and evidence.is_frozen and evidence.member_count == 5
        assert evidence.target_value == 130 and evidence.median_value == 100
        assert await session.scalar(text("SELECT count(*) FROM decision_dispositions")) == 0
        assert await session.scalar(text("SELECT count(*) FROM decision_executions")) == 0
        assert await session.scalar(text("SELECT count(*) FROM decision_trial_publications")) == 0
        assert await session.scalar(text("SELECT count(*) FROM decisions")) == 1
        assert (
            await session.scalar(text("SELECT count(*) FROM comparable_performance_evidence")) == 1
        )
    decision = await SqlAlchemyDecisionRepository(db.sessions).get(decision_id)
    assert decision is not None
    context = DecisionContextV1.model_validate_json(decision.context_json)
    assert context.routing_status == RoutingStatus.WEAK_EVIDENCE_EXPERIMENT
    assert len(context.performance_evidence) == 1 and not context.association_evidence
    validate_decision(context, decision.output)
    # Before the frozen Stage 10 artifact existed, the real selector was generic-only.
    assert evidence.available_at is not None
    before = await BuildDecisionContext(
        SqlAlchemyDecisionContextReadRepository(db.sessions)
    ).execute(
        creator_id=DEMO_CREATOR_ID,
        social_account_id=DEMO_ACCOUNT_ID,
        decision_at=evidence.available_at - timedelta(microseconds=1),
    )
    assert before.routing_status == RoutingStatus.GENERIC_ONLY
    with pytest.raises(ValueError, match=ACCEPT_FIRST):
        await operator.run("publications")

    async def session_dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    monkeypatch.setattr("app.api.creator_auth.get_settings", lambda: settings)
    app.dependency_overrides[get_session] = session_dependency
    app.dependency_overrides[get_view_service] = lambda: views
    headers = {
        "Authorization": f"Bearer {issue_creator_token(DEMO_CREATOR_ID, settings)}",
        "X-Social-Account-Id": str(DEMO_ACCOUNT_ID),
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            root = f"/api/v1/decisions/{decision_id}"
            read = await client.get("/api/v1/decisions/current", headers=headers)
            assert read.status_code == 200
            assert read.json()["decision"]["can_accept"]
            assert read.json()["decision"]["disposition"] is None
            assert read.json()["decision"]["trials"] == []
            accepted = await client.post(f"{root}/accept", headers=headers)
            assert accepted.status_code == 200
            assert accepted.json()["disposition"] == "accepted"
            assert accepted.json()["linked_trials"] == 0
            assert accepted.json()["outcome"]["lifecycle_status"] == "pending_publication"
            assert [t["condition"] for t in accepted.json()["trials"]] == ["control", "treatment"]
            assert "HUMAN CHOICE PRESERVED" in await operator.run("decision")
            invocation_at = await views.database_now()
            publications = await operator.run("publications")
            assert "RETURN TO WEB AND LINK" in publications
            assert await operator.run("publications") == publications
            async with db.sessions() as session:
                assert (
                    await session.scalar(text("SELECT count(*) FROM decision_trial_publications"))
                    == 0
                )
                assert await session.scalar(text("SELECT count(*) FROM decision_executions")) == 1
                assert await session.scalar(select(func.count()).select_from(ContentItem)) == 8
                intent_at = await session.scalar(
                    text("SELECT available_at FROM decision_executions")
                )
                assert intent_at is not None
                rows = tuple(
                    (
                        await session.scalars(
                            select(ContentItem).where(
                                ContentItem.external_content_id.like(f"{DEMO_VERSION}-%-trial-%")
                            )
                        )
                    ).all()
                )
                assert len(rows) == 2
                for item in rows:
                    assert item.published_at is not None
                    assert (
                        intent_at
                        <= invocation_at
                        <= item.published_at
                        <= await views.database_now()
                    )
                    assert item.fetched_at >= item.published_at
            ids: dict[int, str] = {}
            for number in (1, 2):
                candidates = await client.get(
                    f"{root}/trials/{number}/candidate-content", headers=headers
                )
                assert candidates.status_code == 200
                assert len(candidates.json()["items"]) == 2
                assert all(
                    "historical" not in item["caption"] for item in candidates.json()["items"]
                )
                selected = next(
                    item
                    for item in candidates.json()["items"]
                    if f"trial {number}" in item["caption"]
                )
                ids[number] = selected["content_item_id"]
            for number in (1, 2):
                linked = await client.post(
                    f"{root}/trials/{number}/link-content",
                    headers=headers,
                    json={"content_item_id": ids[number]},
                )
                assert linked.status_code == 200
                assert linked.json()["linked_trials"] == number
                trial = linked.json()["trials"][number - 1]
                assert trial["content_item_id"] == ids[number]
                assert trial["platform"] == "instagram"
                assert f"trial {number}" in trial["caption"]
                assert trial["published_at"] is not None
                assert linked.json()["execution_protocol"]["status"] == "on_protocol"
                assert linked.json()["outcome"]["lifecycle_status"] == (
                    "pending_publication" if number == 1 else "pending_maturity"
                )
                # Identical reads retain presentation and create no lifecycle artifacts.
                refreshed = await client.get(root, headers=headers)
                assert refreshed.json() == linked.json()
            assert await operator.run("publications") == publications
            async with db.sessions() as session:
                assert (
                    await session.scalar(text("SELECT count(*) FROM decision_trial_publications"))
                    == 2
                )
                assert (
                    await session.scalar(text("SELECT count(*) FROM decision_outcome_evaluations"))
                    == 0
                )
                assert await session.scalar(select(func.count()).select_from(ContentItem)) == 8
    finally:
        app.dependency_overrides.clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_abstention_is_not_replaced_or_saved(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    settings = Settings(_env_file=None, database_url=db.url)  # pyright: ignore[reportCallIssue]
    operator = PrepareHumanDemo(settings, db.sessions, ContextProvider(abstain=True))
    for _ in range(2):
        with pytest.raises(ValueError, match="no Decision saved"):
            await operator.run("decision")
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(DecisionRow)) == 0
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 6
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 6
        assert (
            await session.scalar(select(func.count()).select_from(ComparablePerformanceEvidence))
            == 1
        )
