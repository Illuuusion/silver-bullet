"""Shared SQL selection for existing textual transcript evidence."""

from sqlalchemy import and_, exists, or_, select, tuple_
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.content.models import ContentTranscript


def selected_transcript_predicate() -> ColumnElement[bool]:
    manual = aliased(ContentTranscript)
    newer_machine = aliased(ContentTranscript)
    manual_exists = exists(
        select(manual.id).where(
            manual.media_asset_id == ContentTranscript.media_asset_id,
            manual.language == ContentTranscript.language,
            manual.origin == "manual",
        )
    ).correlate(ContentTranscript)
    newer_machine_exists = exists(
        select(newer_machine.id).where(
            newer_machine.media_asset_id == ContentTranscript.media_asset_id,
            newer_machine.language == ContentTranscript.language,
            newer_machine.origin == "stt",
            newer_machine.text != "",
            tuple_(
                newer_machine.stt_version,
                newer_machine.model_id,
                newer_machine.config_version,
            )
            > tuple_(
                ContentTranscript.stt_version,
                ContentTranscript.model_id,
                ContentTranscript.config_version,
            ),
        )
    ).correlate(ContentTranscript)
    return or_(
        ContentTranscript.origin == "manual",
        and_(
            ContentTranscript.origin == "stt",
            ContentTranscript.text != "",
            ~manual_exists,
            ~newer_machine_exists,
        ),
    )
