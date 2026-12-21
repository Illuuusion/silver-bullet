"""Local operator preparation; acceptance and publication linkage stay in the web UI."""

import argparse
import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.analytics.comparable_measurements import ComparableRawMetric
from app.analytics.metric_horizons import MetricHorizon
from app.config import Settings, get_settings
from app.content.datasets import canonical_bytes
from app.content.models import ComparablePerformanceEvidence, ContentItem
from app.creators.models import Creator
from app.decision.build_context import BuildDecisionContext
from app.decision.context import CreatorGoal, RoutingStatus
from app.decision.decision import DecisionInsertV1, DecisionStatus, DecisionV1
from app.decision.generate import DecisionProvider, GenerateDecision
from app.infrastructure.database import SessionLocal, close_database
from app.infrastructure.ollama_decisions import OllamaDecisionProvider
from app.infrastructure.persistence.comparable_performance import BuildComparablePerformanceEvidence
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.infrastructure.persistence.decision_context import SqlAlchemyDecisionContextReadRepository
from app.infrastructure.persistence.decisions import DecisionRow, SqlAlchemyDecisionRepository
from app.infrastructure.persistence.social_content import (
    SqlAlchemyContentItemRepository,
    SqlAlchemyMetricSnapshotRepository,
    SqlAlchemyProviderPayloadRepository,
)
from app.social.application.dtos import (
    NormalizedContentItem,
    NormalizedMetricSnapshot,
    ProviderPayloadInput,
)
from app.social.models import SocialAccount, SocialPlatform

DEMO_CREATOR_ID = UUID("d1000000-0000-4000-8000-000000000001")
DEMO_ACCOUNT_ID = UUID("d1000000-0000-4000-8000-000000000002")
DEMO_VERSION = "local-human-demo-v1"
DEMO_NAME = "Local Human Demo Creator"
ACCEPT_FIRST = "Accept the demo Decision in the web UI first."


def require_local(settings: Settings) -> None:
    if settings.environment != "development":
        raise ValueError("Human demo preparation requires APP_ENVIRONMENT=development")
    database_error = "Local human demo preparation requires a loopback PostgreSQL target."
    try:
        database = make_url(settings.database_url)
        origin = urlsplit(settings.database_url)
        port = origin.port
    except (ArgumentError, ValueError):
        raise ValueError(database_error) from None
    # asyncpg query options can override authority fields (including host/DSN).
    # Permit only plain TCP URLs, not routing options, multi-host or socket forms.
    # Raw delimiters matter: parsers normalize empty queries/fragments away.
    if (
        database.drivername != "postgresql+asyncpg"
        or database.host not in {"localhost", "127.0.0.1", "::1"}
        or database.query
        or "?" in settings.database_url
        or "#" in settings.database_url
        or origin.netloc.rsplit("@", 1)[-1].endswith(":")
        or database.port != port
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError(database_error)
    origin = urlsplit(settings.ollama_base_url)
    if (
        origin.scheme != "http"
        or origin.hostname not in {"localhost", "127.0.0.1", "::1"}
        or origin.username
        or origin.password
        or origin.path not in {"", "/"}
        or origin.query
        or origin.fragment
        or settings.llm_provider != "ollama"
        or settings.ollama_model != "qwen3:14b"
    ):
        raise ValueError("Human demo preparation requires local Ollama qwen3:14b")


class _ExperimentRepository:
    """Do not persist abstention/generic output or manufacture a replacement experiment."""

    def __init__(self, repository: SqlAlchemyDecisionRepository) -> None:
        self._repository = repository

    async def insert(self, decision: DecisionInsertV1) -> DecisionV1:
        if decision.output.status != DecisionStatus.WEAK_EVIDENCE_EXPERIMENT:
            raise ValueError(
                "Local model did not propose a weak-evidence experiment; no Decision saved"
            )
        return await self._repository.insert(decision)


class _RoutingRepairProvider:
    """Clarify an actual routing rejection through the provider's existing repair input."""

    def __init__(self, provider: DecisionProvider) -> None:
        self._provider = provider
        self.producer = provider.producer

    async def generate(self, context_json: str, repair_error: str | None = None) -> str:
        if repair_error:
            repair_error += (
                ". The supplied routing_status is weak_evidence_experiment: generic_ideation "
                "and personalized_experiment are invalid. Valid statuses are "
                "weak_evidence_experiment or a context-supported abstain. An experiment may "
                "cite the supplied performance_evidence without semantic/association evidence; "
                "output.uncertainties MUST include {kind: limited_evidence} and may also include "
                "{kind: missing_evidence}. Use experiment_proposal.rationale_kind="
                "performance_comparison. experiment_proposal.evidence_refs MUST cite the exact "
                "performance_evidence[].ref, NOT a content ref or source_identity. "
                "Use only the supplied allowed_success_measures. "
                "No semantic or association artifacts exist in this context, so do not produce "
                "content_attribute/descriptive_association observations or a "
                "non_causal_association interpretation. Interpretations may be empty."
            )
        return await self._provider.generate(context_json, repair_error)


class PrepareHumanDemo:
    def __init__(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
        provider: DecisionProvider | None = None,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._provider = provider
        self._views = GetCreatorDecisionView(sessions)

    @asynccontextmanager
    async def _operator_lock(self) -> AsyncGenerator[None]:
        # Session advisory lock on an AUTOCOMMIT connection: no inference in a DB transaction.
        engine = self._sessions.kw.get("bind")
        if not isinstance(engine, AsyncEngine):
            raise ValueError("A bound PostgreSQL session factory is required")
        async with engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            locked = await connection.scalar(text("SELECT pg_try_advisory_lock(1017326001)"))
            if not locked:
                raise ValueError(
                    "Another human demo preparation is running; retry after it finishes"
                )
            try:
                yield
            finally:
                await connection.execute(text("SELECT pg_advisory_unlock(1017326001)"))

    async def run(self, phase: str) -> str:
        require_local(self._settings)
        if phase == "completed":
            raise ValueError(
                "COMPLETED OUTCOME DEMO DEFERRED: canonical execution uses current database time; "
                "no historical clock/default override is permitted."
            )
        if phase not in {"decision", "publications"}:
            raise ValueError("Unknown human demo phase")
        async with self._operator_lock():
            if phase == "decision":
                decision = await self._prepare_decision()
                view = await self._views.detail(
                    decision.decision_id,
                    DEMO_CREATOR_ID,
                    DEMO_ACCOUNT_ID,
                    await self._views.database_now(),
                )
                message = (
                    "DEMO DECISION READY — OPEN WEB AND ACCEPT"
                    if view.can_accept
                    else "DEMO DECISION REUSED — EXISTING HUMAN CHOICE PRESERVED"
                )
                experiment = decision.output.experiment_proposal
                assert experiment is not None
                return (
                    f"{message}\ncreator_id: {DEMO_CREATOR_ID}\naccount_id: {DEMO_ACCOUNT_ID}"
                    f"\naccount: instagram · human_demo\ndecision_id: {decision.decision_id}"
                    f"\nstatus: {decision.output.status.value}"
                    f"\ntrial_count: {experiment.trial_count}"
                )
            count = await self._prepare_publications()
            return f"DEMO PUBLICATIONS READY — RETURN TO WEB AND LINK\npublication_count: {count}"

    async def _account(self, now: datetime, *, create: bool) -> None:
        async with self._sessions.begin() as session:
            creator = await session.get(Creator, DEMO_CREATOR_ID)
            account = await session.get(SocialAccount, DEMO_ACCOUNT_ID)
            if creator is not None and creator.display_name != DEMO_NAME:
                raise ValueError("Demo creator identity collision; existing data was not changed")
            if account is not None and (
                account.creator_id != DEMO_CREATOR_ID
                or account.platform != SocialPlatform.INSTAGRAM
                or account.external_account_id != DEMO_VERSION
                or account.provider_api_version != DEMO_VERSION
                or account.raw_payload != {"demo_scenario": DEMO_VERSION}
            ):
                raise ValueError("Demo account identity collision; existing data was not changed")
            if not create and (creator is None or account is None):
                raise ValueError(ACCEPT_FIRST)
            if creator is None:
                session.add(Creator(id=DEMO_CREATOR_ID, display_name=DEMO_NAME))
                await session.flush()
            if account is None:
                session.add(
                    SocialAccount(
                        id=DEMO_ACCOUNT_ID,
                        creator_id=DEMO_CREATOR_ID,
                        platform=SocialPlatform.INSTAGRAM,
                        external_account_id=DEMO_VERSION,
                        handle="human_demo",
                        display_name="Local Human Demo — Interactive",
                        raw_payload={"demo_scenario": DEMO_VERSION},
                        provider_api_version=DEMO_VERSION,
                        fetched_at=now,
                    )
                )

    async def _existing_decision(self) -> DecisionV1 | None:
        async with self._sessions() as session:
            ids = tuple(
                (
                    await session.scalars(
                        select(DecisionRow.decision_id).where(
                            DecisionRow.creator_id == DEMO_CREATOR_ID,
                            DecisionRow.social_account_id == DEMO_ACCOUNT_ID,
                        )
                    )
                ).all()
            )
        if len(ids) > 1:
            raise ValueError(
                "Unexpected multiple demo Decisions; refusing to choose or add another"
            )
        if not ids:
            return None
        decision = await SqlAlchemyDecisionRepository(self._sessions).get(ids[0])
        if decision is None or decision.output.status != DecisionStatus.WEAK_EVIDENCE_EXPERIMENT:
            raise ValueError("Existing demo Decision is not a valid weak-evidence experiment")
        return decision

    async def _content(
        self,
        session: AsyncSession,
        identity: str,
        caption: str,
        published_at: datetime,
        fetched_at: datetime,
    ) -> ContentItem:
        repository = SqlAlchemyContentItemRepository(session)
        existing = await repository.find_by_provider_identity(DEMO_ACCOUNT_ID, identity)
        if existing is None:
            existing = await repository.create(
                DEMO_ACCOUNT_ID,
                "instagram",
                NormalizedContentItem(
                    provider_content_id=identity,
                    kind="short_video",
                    caption=caption,
                    permalink=None,
                    published_at=published_at,
                    duration_seconds=Decimal("15"),
                    raw_payload={"demo_scenario": DEMO_VERSION},
                    provider_api_version=DEMO_VERSION,
                    fetched_at=fetched_at,
                ),
            )
        item = await session.get(ContentItem, existing.id)
        assert item is not None
        if (
            item.provider_api_version != DEMO_VERSION
            or item.raw_payload != {"demo_scenario": DEMO_VERSION}
            or item.caption != caption
            or item.published_at is None
        ):
            raise ValueError("Demo content identity collision; existing data was not changed")
        return item

    async def _prepare_decision(self) -> DecisionV1:
        now = await self._views.database_now()
        await self._account(now, create=True)
        existing = await self._existing_decision()
        if existing is not None:
            return existing
        target_id: UUID | None = None
        async with self._sessions.begin() as session:
            for index, value in enumerate((80, 90, 100, 110, 120, 130), 1):
                identity = f"{DEMO_VERSION}-history-{index}"
                item = await self._content(
                    session,
                    identity,
                    f"Local demo historical post {index} — synthetic evidence",
                    now - timedelta(days=13 - index),
                    now,
                )
                assert item.published_at is not None
                observed_at = item.published_at + timedelta(hours=24)
                payload_input = ProviderPayloadInput(
                    provider="instagram",
                    resource_type="metrics",
                    external_id=identity,
                    payload={"demo_scenario": DEMO_VERSION, "views": value},
                    provider_api_version=DEMO_VERSION,
                    fetched_at=now,
                )
                payload_input = replace(
                    payload_input,
                    payload_sha256=sha256(canonical_bytes(payload_input.payload)).hexdigest(),
                )
                payloads = SqlAlchemyProviderPayloadRepository(session)
                payload = await payloads.find_by_identity(payload_input)
                if payload is None:
                    payload = await payloads.create(payload_input, DEMO_ACCOUNT_ID, item.id)
                snapshots = SqlAlchemyMetricSnapshotRepository(session)
                if await snapshots.find_by_observation(item.id, "views", observed_at) is None:
                    await snapshots.create(
                        item.id,
                        payload.id,
                        NormalizedMetricSnapshot(
                            metric_name="views",
                            metric_value=Decimal(value),
                            observed_at=observed_at,
                            fetched_at=now,
                            provider_payload=payload_input,
                        ),
                    )
                target_id = item.id
        assert target_id is not None
        evidence = await BuildComparablePerformanceEvidence(self._sessions).execute(
            creator_id=DEMO_CREATOR_ID,
            content_item_id=target_id,
            horizon=MetricHorizon.HOURS_24,
            metric=ComparableRawMetric.VIEWS,
        )
        if not isinstance(evidence, ComparablePerformanceEvidence):
            raise ValueError("Canonical demo performance evidence is unavailable")
        context = await BuildDecisionContext(
            SqlAlchemyDecisionContextReadRepository(self._sessions)
        ).execute(
            creator_id=DEMO_CREATOR_ID,
            social_account_id=DEMO_ACCOUNT_ID,
            decision_at=await self._views.database_now(),
            goal=CreatorGoal(
                text="Explore a small two-trial hook or CTA presence experiment in this explicit "
                "synthetic local demo. Evidence is limited and does not establish causality.",
                target_metric="views",
                target_horizon="24h",
            ),
        )
        if context.routing_status != RoutingStatus.WEAK_EVIDENCE_EXPERIMENT:
            raise ValueError("Canonical context did not route to weak-evidence experiment")
        provider = self._provider or await OllamaDecisionProvider.from_local_runtime(self._settings)
        return await GenerateDecision(
            _RoutingRepairProvider(provider),
            _ExperimentRepository(SqlAlchemyDecisionRepository(self._sessions)),
        )(context)

    async def _prepare_publications(self) -> int:
        invocation_at = await self._views.database_now()
        await self._account(invocation_at, create=False)
        decision = await self._existing_decision()
        if decision is None:
            raise ValueError(ACCEPT_FIRST)
        view = await self._views.detail(
            decision.decision_id,
            DEMO_CREATOR_ID,
            DEMO_ACCOUNT_ID,
            invocation_at,
        )
        if view.disposition != "accepted" or view.execution_id is None or not view.trials:
            raise ValueError(ACCEPT_FIRST)
        if view.execution_protocol is None or view.execution_protocol.status != "on_protocol":
            raise ValueError("Demo execution is no longer on protocol; no publications created")
        async with self._sessions.begin() as session:
            intent_at = await session.scalar(
                text("SELECT available_at FROM decision_executions WHERE id = :id"),
                {"id": view.execution_id},
            )
            if intent_at is None or intent_at > invocation_at:
                raise ValueError("Demo execution intent is unavailable at invocation")
            for trial in view.trials:
                item = await self._content(
                    session,
                    f"{DEMO_VERSION}-{view.execution_id}-trial-{trial.trial_number}",
                    f"Demo {trial.condition.upper()} post — trial {trial.trial_number}",
                    invocation_at,
                    invocation_at,
                )
                if item.published_at is None or not intent_at <= item.published_at <= invocation_at:
                    raise ValueError(
                        "Existing demo publication does not satisfy execution chronology"
                    )
        return len(view.trials)


async def _run(phase: str) -> None:
    try:
        print(await PrepareHumanDemo(get_settings()).run(phase))
    finally:
        await close_database()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("decision", "publications", "completed"))
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.phase))
    except Exception as error:
        # Never emit SQL, configuration inputs, provider bodies or credentials.
        message = str(error) if type(error) is ValueError else type(error).__name__
        parser.exit(
            1,
            f"WAITING FOR MANUAL ACCEPT\n{message}\n"
            if message == ACCEPT_FIRST
            else f"Human demo preparation failed: {message}\n",
        )


if __name__ == "__main__":
    main()
