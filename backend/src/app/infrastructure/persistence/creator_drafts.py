"""Creator-session brief actions; no generation, disposition or provider side effects."""

from datetime import datetime
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from app.analytics.metric_horizons import (
    METRIC_HORIZON_AGES,
    METRIC_HORIZON_TOLERANCES,
    MetricHorizon,
)
from app.content.models import ContentItem, MetricSnapshot
from app.creators.models import Creator
from app.decision.decision import DecisionStatus
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.creator_decision_views import (
    CreatorDecisionConflict,
    CreatorDecisionNotFound,
    GetCreatorDecisionView,
)
from app.infrastructure.persistence.decision_refresh import (
    DecisionRefreshBusy,
    creator_serialization,
)
from app.infrastructure.persistence.decisions import DecisionRow
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.planning.draft_publication import (
    DraftObservation,
    DraftPublication,
    LinkDraftPublication,
    publication_identity,
)
from app.planning.models import ContentBrief
from app.planning.reel_briefs import (
    CreatorContext,
    PrepareBrief,
    PreparedBrief,
    ProductionPlan,
    Readiness,
    ReelReference,
    ReelReferenceCandidate,
    evaluate_readiness,
    prepare_brief,
)
from app.social.models import ProviderPayload, SocialAccount


class DraftFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    objective: str = Field(min_length=1, max_length=500)
    concept: str = Field(min_length=1, max_length=2000)
    hook: str = Field(max_length=500)
    intended_content_format: str = Field(min_length=1, max_length=128)


class SaveDraft(DraftFields):
    version: int = Field(ge=1)
    creator_context: CreatorContext | None = None
    production_plan: ProductionPlan | None = None


class CreatorDraft(DraftFields):
    creator_context: CreatorContext | None = None
    production_plan: ProductionPlan | None = None
    readiness: Readiness
    id: UUID
    version: int
    idea: str
    explanation: str
    uncertainty_kinds: tuple[str, ...]
    publication: DraftPublication | None = None
    observations: tuple[DraftObservation, ...] = ()
    publication_confirmed_at: datetime | None = None
    reference_state: str | None = None


def safe_publication_permalink(value: str | None) -> str | None:
    if not value:
        return None
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or url.netloc not in {"www.instagram.com", "instagram.com"}
        or url.query
        or url.fragment
        or not url.path.startswith("/reel/")
        or len(url.path.strip("/").split("/")) != 2
    ):
        return None
    return value


class CreatorDrafts:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = sessions
        self._views = GetCreatorDecisionView(sessions)

    async def use(self, creator: UUID, account: UUID, decision: UUID) -> CreatorDraft:
        try:
            async with creator_serialization(self._sessions, creator):
                now = await self._views.database_now()
                view = await self._views.detail(decision, creator, account, now)
                if view.canonical_status != DecisionStatus.GENERIC_IDEATION:
                    raise CreatorDecisionConflict("Only generic ideas can become drafts")
                async with self._sessions.begin() as session:
                    existing = await session.scalar(
                        select(ContentBrief).where(
                            ContentBrief.source_decision_id == decision,
                            ContentBrief.creator_id == creator,
                        )
                    )
                    if existing is not None:
                        return await self._project(existing, creator, account)
                    current = await self._views.current(creator, account, now)
                    if current.decision is None or current.decision.decision_id != decision:
                        raise CreatorDecisionConflict("Recommendation is no longer current")
                    language = await session.scalar(
                        select(Creator.preferred_language).where(Creator.id == creator)
                    )
                    concept = view.headline
                    if language == "ru":
                        concept = {
                            "Explain a common process": "Объясните привычный процесс",
                            "Answer a common question": "Ответьте на частый вопрос",
                            "Demonstrate a simple technique": "Покажите простой приём",
                        }[view.headline]
                    model = ContentBrief(
                        creator_id=creator,
                        source_decision_id=decision,
                        status="draft",
                        objective=concept,
                        concept=concept,
                        hook="",
                        intended_content_format="Короткое видео"
                        if language == "ru"
                        else "Short video",
                    )
                    session.add(model)
                    await session.flush()
                    result = await self._project(model, creator, account)
                return result
        except DecisionRefreshBusy as error:
            raise CreatorDecisionConflict("Recommendation is updating; retry") from error

    async def _owned(
        self, session: AsyncSession, creator: UUID, brief: UUID, *, lock: bool = False
    ) -> ContentBrief:
        query = select(ContentBrief).where(
            ContentBrief.id == brief,
            ContentBrief.creator_id == creator,
            ContentBrief.source_decision_id.is_not(None),
        )
        model = await session.scalar(query.with_for_update() if lock else query)
        if model is None:
            raise CreatorDecisionNotFound("Draft not found")
        return model

    async def _project(self, model: ContentBrief, creator: UUID, account: UUID) -> CreatorDraft:
        assert model.source_decision_id is not None
        view = await self._views.detail(
            model.source_decision_id, creator, account, await self._views.database_now()
        )
        publication = None
        observations: list[DraftObservation] = []
        if model.published_content_item_id is not None:
            async with self._sessions() as session:
                content = await session.scalar(
                    self._publications(creator, account).where(
                        ContentItem.id == model.published_content_item_id
                    )
                )
                if content is None:
                    raise CreatorDecisionNotFound("Publication unavailable")
                publication = self._publication(content)
                now = await session.scalar(select(func.clock_timestamp()))
                assert now is not None and content.published_at is not None
                for horizon in MetricHorizon:
                    target = content.published_at + METRIC_HORIZON_AGES[horizon]
                    deadline = target + METRIC_HORIZON_TOLERANCES[horizon]
                    available = await session.scalar(
                        select(
                            exists().where(
                                MetricSnapshot.content_item_id == content.id,
                                MetricSnapshot.metric_name == "views",
                                MetricSnapshot.observed_at >= target,
                                MetricSnapshot.observed_at <= deadline,
                                MetricSnapshot.observed_at <= now,
                                MetricSnapshot.metric_available_at.is_not(None),
                                func.greatest(
                                    MetricSnapshot.metric_available_at, MetricSnapshot.fetched_at
                                )
                                <= now,
                            )
                        )
                    )
                    observations.append(
                        DraftObservation(
                            horizon=horizon.value,
                            state="available"
                            if available
                            else "pending"
                            if now <= deadline
                            else "unavailable",
                        )
                    )
        context = CreatorContext.model_validate(model.creator_context or {})
        reference_state = None
        if context.reel_reference is not None:
            async with self._sessions() as session:
                candidate = await self._reference(session, creator, account, context.reel_reference)
            reference_state = "available" if candidate else "unavailable"
        plan = (
            ProductionPlan.model_validate(model.production_plan) if model.production_plan else None
        )
        readiness = evaluate_readiness(
            context,
            plan,
            concept=model.concept,
            objective=model.objective,
            hook=model.hook,
            intended_content_format=model.intended_content_format,
        )
        if reference_state == "unavailable":
            readiness = Readiness(unresolved=(*readiness.unresolved, "reel_reference"))
        return CreatorDraft(
            reference_state=reference_state,
            creator_context=context if model.creator_context is not None else None,
            production_plan=plan,
            readiness=readiness,
            id=model.id,
            version=model.version,
            objective=model.objective,
            concept=model.concept,
            hook=model.hook,
            intended_content_format=model.intended_content_format,
            idea=view.headline,
            explanation=view.evidence_summary,
            uncertainty_kinds=tuple(kind.value for kind in view.uncertainty_kinds),
            publication=publication,
            observations=tuple(observations),
            publication_confirmed_at=model.publication_confirmed_at,
        )

    def _publications(self, creator: UUID, account: UUID):
        # A canonical imported Reel, never a browser-supplied provider identity.
        return (
            select(ContentItem)
            .options(
                load_only(
                    ContentItem.id,
                    ContentItem.social_account_id,
                    ContentItem.external_content_id,
                    ContentItem.published_at,
                    ContentItem.permalink,
                    ContentItem.caption,
                )
            )
            .join(SocialAccount)
            .where(
                SocialAccount.creator_id == creator,
                SocialAccount.id == account,
                SocialAccount.platform == "instagram",
                ContentItem.platform == "instagram",
                ContentItem.kind == "short_video",
                ContentItem.published_at.is_not(None),
                ContentItem.published_at <= func.clock_timestamp(),
                exists().where(
                    ProviderPayload.content_item_id == ContentItem.id,
                    ProviderPayload.social_account_id == account,
                    ProviderPayload.external_id == ContentItem.external_content_id,
                    ProviderPayload.platform == ContentItem.platform,
                    ProviderPayload.resource_type == "content",
                ),
            )
        )

    @staticmethod
    def _publication(content: ContentItem) -> DraftPublication:
        assert content.published_at is not None
        return DraftPublication(
            content_item_id=content.id,
            caption=content.caption,
            published_at=content.published_at,
            permalink=safe_publication_permalink(content.permalink),
            publication_identity=publication_identity(
                content.id,
                content.social_account_id,
                content.external_content_id,
                content.published_at,
            ),
        )

    async def publications(
        self, creator: UUID, account: UUID, brief: UUID, *, offset: int = 0
    ) -> tuple[DraftPublication, ...]:
        async with self._sessions() as session:
            model = await self._owned(session, creator, brief)
            await self._project(model, creator, account)
            if model.published_content_item_id is not None:
                return ()
            rows = await session.scalars(
                self._publications(creator, account)
                .where(
                    ~exists().where(ContentBrief.published_content_item_id == ContentItem.id),
                    ~exists(
                        select(1)
                        .select_from(text("decision_trial_publications p"))
                        .where(text("p.content_item_id = content_items.id"))
                    ),
                )
                .order_by(ContentItem.published_at.desc(), ContentItem.id.desc())
                .offset(offset)
                .limit(50)
            )
            return tuple(self._publication(row) for row in rows)

    @staticmethod
    def _reference_candidate(content: ContentItem) -> ReelReferenceCandidate:
        publication = CreatorDrafts._publication(content)
        return ReelReferenceCandidate(
            content_item_id=content.id,
            caption=content.caption,
            published_at=publication.published_at,
            permalink=publication.permalink,
            reference_identity=sha256(
                f"creator_reel_reference:{publication.publication_identity}".encode()
            ).hexdigest(),
        )

    async def _reference(
        self,
        session: AsyncSession,
        creator: UUID,
        account: UUID,
        reference: ReelReference,
        *,
        lock: bool = False,
    ) -> ReelReferenceCandidate | None:
        query = self._publications(creator, account).where(
            ContentItem.id == reference.content_item_id
        )
        content = await session.scalar(query.with_for_update(of=ContentItem) if lock else query)
        if content is None:
            return None
        candidate = self._reference_candidate(content)
        if (
            candidate.reference_identity != reference.reference_identity
            or candidate.published_at != reference.published_at
        ):
            return None
        return candidate

    async def references(
        self, creator: UUID, account: UUID, brief: UUID, *, offset: int = 0
    ) -> tuple[ReelReferenceCandidate, ...]:
        async with self._sessions() as session:
            model = await self._owned(session, creator, brief)
            await self._project(model, creator, account)
            if model.status != "draft":
                return ()
            rows = await session.scalars(
                self._publications(creator, account)
                .order_by(ContentItem.published_at.desc(), ContentItem.id.desc())
                .offset(offset)
                .limit(50)
            )
            # References may already have publication/trial links. They reserve nothing.
            return tuple(self._reference_candidate(row) for row in rows)

    async def link(
        self, creator: UUID, account: UUID, brief: UUID, data: LinkDraftPublication
    ) -> CreatorDraft:
        from app.workflows.metric_horizon_collection import (
            METRIC_HORIZON_COLLECTION_REQUESTED,
            MetricHorizonCollectionWorkflowInput,
            metric_horizon_collection_workflow_id,
        )

        async with self._sessions.begin() as session:
            model = await self._owned(session, creator, brief, lock=True)
            await self._project(model, creator, account)
            content = await session.scalar(
                self._publications(creator, account)
                .where(ContentItem.id == data.content_item_id)
                .with_for_update(of=ContentItem)
            )
            if content is None:
                raise CreatorDecisionNotFound("Publication not found")
            if self._publication(content).publication_identity != data.publication_identity:
                raise CreatorDecisionConflict("Publication changed; reload")
            if model.published_content_item_id == content.id:
                return await self._project(model, creator, account)
            if model.status != "draft" or model.version != data.version:
                raise CreatorDecisionConflict("Draft changed; reload")
            if await session.scalar(
                select(ContentBrief.id).where(ContentBrief.published_content_item_id == content.id)
            ) or await session.scalar(
                text(
                    "SELECT trial_id FROM decision_trial_publications WHERE content_item_id = :id"
                ),
                {"id": content.id},
            ):
                raise CreatorDecisionConflict("Publication already linked")
            model.published_content_item_id = content.id
            model.publication_confirmed_at = await session.scalar(select(func.clock_timestamp()))
            model.status = "published"
            model.version += 1
            data_input = MetricHorizonCollectionWorkflowInput(
                creator_id=creator, content_item_id=content.id
            )
            session.add(
                OutboxEvent(
                    event_type=METRIC_HORIZON_COLLECTION_REQUESTED,
                    aggregate_id=content.id,
                    payload={"creator_id": str(creator), "content_item_id": str(content.id)},
                    deduplication_key=metric_horizon_collection_workflow_id(data_input),
                )
            )
            await session.flush()
        return await self.get(creator, account, brief)

    async def get(self, creator: UUID, account: UUID, brief: UUID) -> CreatorDraft:
        async with self._sessions() as session:
            return await self._project(await self._owned(session, creator, brief), creator, account)

    async def prepare(
        self, creator: UUID, account: UUID, brief: UUID, data: PrepareBrief
    ) -> PreparedBrief:
        async with self._sessions() as session:
            model = await self._owned(session, creator, brief)
            await self._project(model, creator, account)
            if model.status != "draft" or model.version != data.version:
                raise CreatorDecisionConflict("Draft changed; reload before preparing")
            if data.creator_context.reel_reference is not None and not await self._reference(
                session, creator, account, data.creator_context.reel_reference
            ):
                raise CreatorDecisionConflict("Reference unavailable; select again or remove it")
            return prepare_brief(data.creator_context, data.language)

    async def save(
        self, creator: UUID, account: UUID, brief: UUID, data: SaveDraft
    ) -> CreatorDraft:
        async with self._sessions.begin() as session:
            model = await self._owned(session, creator, brief, lock=True)
            result_before = await self._project(model, creator, account)  # Account fence.
            if model.status != "draft" or model.version != data.version:
                raise CreatorDecisionConflict("Draft changed; reload before saving")
            context = (
                data.creator_context
                if "creator_context" in data.model_fields_set
                else result_before.creator_context
            )
            if (
                context
                and context.reel_reference
                and not await self._reference(
                    session, creator, account, context.reel_reference, lock=True
                )
            ):
                raise CreatorDecisionConflict("Reference unavailable; select again or remove it")
            for field in DraftFields.model_fields:
                setattr(model, field, getattr(data, field))
            for field in ("creator_context", "production_plan"):
                # Legacy clients omitting new fields must retain already-saved context.
                if field in data.model_fields_set:
                    supplied = getattr(data, field)
                    setattr(model, field, supplied.model_dump(mode="json") if supplied else None)
            # Old clients cannot keep a previous review after modifying its instructions.
            if (
                "production_plan" not in data.model_fields_set
                and model.production_plan
                and (
                    any(
                        getattr(data, field) != getattr(result_before, field)
                        for field in DraftFields.model_fields
                    )
                    or (
                        "creator_context" in data.model_fields_set
                        and data.creator_context != result_before.creator_context
                    )
                )
            ):
                model.production_plan = {**model.production_plan, "creator_reviewed": False}
            model.version += 1
            await session.flush()
            result = await self._project(model, creator, account)
        return result

    async def list(self, creator: UUID, account: UUID) -> tuple[CreatorDraft, ...]:
        async with self._sessions() as session:
            rows = await session.scalars(
                select(ContentBrief)
                .join(DecisionRow, DecisionRow.decision_id == ContentBrief.source_decision_id)
                .where(
                    DecisionRow.social_account_id == account,
                    ContentBrief.creator_id == creator,
                    ContentBrief.source_decision_id.is_not(None),
                )
                .order_by(ContentBrief.created_at.desc())
                .limit(100)
            )
            result: list[CreatorDraft] = []
            for model in rows:
                try:
                    result.append(await self._project(model, creator, account))
                except CreatorDecisionNotFound:
                    continue
            return tuple(result)
