"""Opt-in synthetic review inside generation_demo's guarded disposable environment."""

import json
import os
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select

from app.content.models import ContentItem, MetricSnapshot
from app.creator_studio.contracts import Generate, SaveNote
from app.dev.personalization_fixtures import CASES, NOTE, author
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.ollama_studio import INTERPRET_SYSTEM, OllamaStudio
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.studio_models import ReelProfileRow, StudioJob
from app.social.models import ProviderPayload, SocialAccount, SocialConnection


class ReviewTransport(httpx.AsyncBaseTransport):
    """Capture synthetic-only responses; optionally run the previous system prompt."""

    def __init__(self, before: bool = False) -> None:
        self.inner = httpx.AsyncHTTPTransport()
        self.before = before
        self.responses: list[dict[str, Any]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.before and request.url.path == "/api/chat":
            body = json.loads(request.content)
            body["messages"][0]["content"] = INTERPRET_SYSTEM
            request = httpx.Request(request.method, request.url, json=body)
        response = await self.inner.handle_async_request(request)
        if request.url.path == "/api/chat":
            self.responses.append(json.loads(await response.aread()))
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


async def prepare_review(
    service: CreatorStudio, actor: AuthenticatedCreator, directory: Path
) -> list[UUID]:
    receipts: list[dict[str, Any]] = []
    accounts: list[UUID] = []
    for case in CASES:
        account = uuid4()
        accounts.append(account)
        principal = replace(actor, social_account_id=account)
        async with service.sessions.begin() as session:
            session.add(
                SocialAccount(
                    id=account,
                    creator_id=actor.creator.id,
                    platform="instagram",
                    external_account_id=f"synthetic-{account}",
                    handle=f"synthetic_{case}",
                    display_name=f"Synthetic author: {case}",
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
            )
            await session.flush()
            session.add(
                SocialConnection(
                    creator_id=actor.creator.id,
                    provider="instagram",
                    social_account_id=account,
                    status="disconnected",
                    granted_scopes=[],
                )
            )
        sources, observations = author(case)
        mapped = {source["content_id"]: uuid4() for source in sources}
        for entry in sources:
            item = mapped[entry["content_id"]]
            profile = deepcopy(entry["profile"])
            async with service.sessions.begin() as session:
                session.add(
                    ContentItem(
                        id=item,
                        social_account_id=account,
                        platform="instagram",
                        kind="short_video",
                        external_content_id=f"synthetic-{item}",
                        caption=profile["source"]["caption"],
                        raw_payload={},
                        fetched_at=datetime.now(UTC),
                        published_at=datetime.fromisoformat(profile["source"]["published_at"]),
                    )
                )
                await session.flush()
                payload = ProviderPayload(
                    platform="instagram",
                    resource_type="metrics",
                    external_id=str(item),
                    social_account_id=account,
                    content_item_id=item,
                    payload_sha256="0" * 64,
                    payload={"synthetic_fixture": True},
                    fetched_at=datetime.now(UTC),
                )
                session.add(payload)
                await session.flush()
                for row in observations:
                    if str(row.content_item_id) == entry["content_id"]:
                        session.add(
                            MetricSnapshot(
                                content_item_id=item,
                                provider_payload_id=payload.id,
                                metric_name=row.metric_name,
                                metric_value=row.metric_value,
                                observed_at=row.observed_at,
                                fetched_at=row.observed_at,
                            )
                        )
                await session.flush()
                current = await service.source(session, actor.creator.id, item)
                job = StudioJob(
                    creator_id=actor.creator.id,
                    social_account_id=account,
                    user_id=actor.principal.user.id,
                    session_id=actor.principal.session.id,
                    command_id=uuid4(),
                    kind="profile",
                    target_id=item,
                    state="metadata_only",
                    request={"synthetic_fixture": True},
                    finished_at=datetime.now(UTC),
                )
                session.add(job)
                await session.flush()
                profile["source"] = current["identity"]
                profile["statistical_facts"] = current["identity"]["statistical_facts"]
                profile["evidence_references"] = [str(item)]
                session.add(
                    ReelProfileRow(
                        creator_id=actor.creator.id,
                        content_id=item,
                        job_id=job.id,
                        source_token=current["token"],
                        readiness="metadata_only",
                        profile=profile,
                    )
                )
        for language in ("ru", "en"):
            saved = await service.save_note(
                principal, SaveNote(note=NOTE[language], language=language)
            )
            queued = await service.generate(
                principal, saved["id"], Generate(command_id=uuid4(), version=1)
            )
            job = await service.load_job(queued["id"])
            assert job
            before = deepcopy(job.request)
            # Reproduce the old candidate ceiling and full-JSON word overlap.
            async with service.sessions() as session:
                profiles = list(
                    await session.scalars(
                        select(ReelProfileRow)
                        .join(ContentItem)
                        .where(ContentItem.social_account_id == account)
                        .order_by(ReelProfileRow.created_at.desc())
                        .limit(50)
                    )
                )
            words = set(NOTE[language].lower().split())
            profiles.sort(
                key=lambda row: len(
                    words & set(json.dumps(row.profile, ensure_ascii=False).lower().split())
                ),
                reverse=True,
            )
            old_sources: list[dict[str, Any]] = [
                {
                    "id": str(row.id),
                    "content_id": str(row.content_id),
                    "token": row.source_token,
                    "profile": row.profile,
                }
                for row in profiles[:5]
            ]
            before["sources"] = old_sources
            # Old wire supplied only views at 7d, compared inside selected five.
            for source in old_sources:
                view = next(
                    (
                        row
                        for row in observations
                        if mapped[str(row.content_item_id)] == UUID(source["content_id"])
                        and row.metric_name == "views"
                    ),
                    None,
                )
                if view and len(before["sources"]) >= 2:
                    source["comparable_performance"] = {
                        "metric": "views",
                        "value": str(view.metric_value),
                        "observed_at": view.observed_at.isoformat(),
                        "horizon": "7d_to_7d12h_earliest_observation",
                        "cohort_size": len(before["sources"]),
                        "scope": "selected_profiles_same_account_only",
                        "limitation": "Descriptive observations; no causal success pattern",
                    }
            receipt: dict[str, Any] = {
                "case": case,
                "language": language,
                "account": str(account),
                "note_id": str(saved["id"]),
            }
            for label, context in (("before", before), ("after", job.request)):
                transport = ReviewTransport(before=label == "before")
                model = OllamaStudio("http://127.0.0.1:11434", transport=transport)
                print(f"Synthetic review: {case}/{language}/{label}", flush=True)
                try:
                    result, digest = await model.script(context)
                    receipt[label] = {
                        "script": result.model_dump(mode="json"),
                        "context": context,
                        "digest": digest,
                        "timings": model.last_metrics,
                    }
                    if label == "after":
                        await service.complete_script(job, result, digest)
                except Exception as error:
                    receipt[label] = {
                        "error": str(error),
                        "context": context,
                        "timings": model.last_metrics,
                    }
                    if label == "after":
                        await service.fail(job.id, "invalid_model_output")
                receipt[label]["raw_responses"] = transport.responses
                (directory / "review.json").write_text(
                    json.dumps(
                        {"synthetic_only": True, "runs": [*receipts, receipt]},
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
            receipts.append(receipt)
    return accounts


async def refresh_review(
    service: CreatorStudio, actor: AuthenticatedCreator, directory: Path
) -> list[UUID]:
    """Recheck final policy, preserving original before/initial-after receipts."""
    review = json.loads((directory / "review.json").read_text())
    assert review["synthetic_only"] is True and len(review["runs"]) == 6
    only = os.environ.get("SB_REVIEW_ONLY")
    if only and only not in {f"{run['case']}/{run['language']}" for run in review["runs"]}:
        raise ValueError("Unknown synthetic review case")
    for run in review["runs"]:
        if only and f"{run['case']}/{run['language']}" != only:
            continue
        principal = replace(actor, social_account_id=UUID(run["account"]))
        note = await service.save_note(
            principal, SaveNote(note=NOTE[run["language"]], language=run["language"])
        )
        queued = await service.generate(
            principal, note["id"], Generate(command_id=uuid4(), version=1)
        )
        job = await service.load_job(queued["id"])
        assert job
        transport = ReviewTransport()
        model = OllamaStudio("http://127.0.0.1:11434", transport=transport)
        print(f"Final synthetic review: {run['case']}/{run['language']}", flush=True)
        run.setdefault("initial_after", run["after"])
        run.setdefault("pre_solo_after", run["after"])
        if only:
            run.setdefault("pre_title_after", run["after"])
        try:
            script, digest = await model.script(job.request)
            await service.complete_script(job, script, digest)
            run["note_id"] = str(note["id"])
            run["after"] = {
                "script": script.model_dump(mode="json"),
                "context": job.request,
                "digest": digest,
                "timings": model.last_metrics,
            }
        except Exception as error:
            run["after"] = {
                "error": str(error),
                "context": job.request,
                "timings": model.last_metrics,
            }
            await service.fail(job.id, "invalid_model_output")
        run["after"]["raw_responses"] = transport.responses
        (directory / "review.json").write_text(
            json.dumps(review, ensure_ascii=False, indent=2, default=str)
        )
    return list({UUID(run["account"]) for run in review["runs"]})
