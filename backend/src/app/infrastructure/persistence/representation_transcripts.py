"""Bounded implementation of the unchanged Stage 9 transcript precedence."""

from typing import Literal
from uuid import UUID

from sqlalchemy import Select, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.content.models import ContentTranscript as Transcript
from app.content.representation import RepresentationInputsNotReadyError


def transcript_language_query(
    asset_id: UUID, origin: Literal["manual", "stt"], *, after: str | None = None
) -> Select[tuple[str | None]]:
    query = select(Transcript.language).where(Transcript.media_asset_id == asset_id)
    if origin == "manual":
        query = query.where(Transcript.origin == literal_column("'manual'"))
    else:
        query = query.where(
            Transcript.origin == literal_column("'stt'"),
            Transcript.text != literal_column("''"),
        )
    if after is not None:
        query = query.where(Transcript.language > after)
    return query.order_by(Transcript.language).limit(1)


def transcript_winner_query(
    asset_id: UUID, origin: Literal["manual", "stt", "empty"], language: str | None = None
) -> Select[tuple[UUID]]:
    query = select(Transcript.id).where(Transcript.media_asset_id == asset_id)
    if origin == "manual":
        return (
            query.where(
                Transcript.origin == literal_column("'manual'"),
                Transcript.language == language,
            )
            .order_by(Transcript.created_at.desc(), Transcript.id.desc())
            .limit(1)
        )
    query = query.where(Transcript.origin == literal_column("'stt'"))
    if origin == "stt":
        query = query.where(
            Transcript.text != literal_column("''"),
            Transcript.language == language,
        )
    else:
        query = query.where(Transcript.text == literal_column("''"))
    # STT producer identity is unique per asset. The maximum nonempty producer
    # within the sole language is the sole eligible generated row in the old policy.
    return query.order_by(
        Transcript.stt_version.desc(),
        Transcript.model_id.desc(),
        Transcript.config_version.desc(),
        Transcript.id.desc(),
    ).limit(1)


async def select_representation_transcript(session: AsyncSession, asset_id: UUID) -> UUID | None:
    languages: set[str] = set()
    origins: tuple[Literal["manual", "stt"], ...] = ("manual", "stt")
    for origin in origins:
        first = await session.scalar(transcript_language_query(asset_id, origin))
        if first is None:
            continue  # Canonical constraints require language on manual/nonempty STT.
        second = await session.scalar(transcript_language_query(asset_id, origin, after=first))
        languages.add(first)
        if second is not None or len(languages) > 1:
            raise RepresentationInputsNotReadyError(
                "multiple transcript languages require an explicit transcript ID"
            )
    if languages:
        language = next(iter(languages))
        manual = await session.scalar(transcript_winner_query(asset_id, "manual", language))
        if manual is not None:
            return manual
        return await session.scalar(transcript_winner_query(asset_id, "stt", language))
    return await session.scalar(transcript_winner_query(asset_id, "empty"))
