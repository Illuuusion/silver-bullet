"""Only creator-confirmed reference subjects cross the deterministic generation boundary."""

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.planning.reel_briefs import CreatorContext, ReelReference, prepare_brief
from test_reel_briefs import context


@pytest.mark.parametrize("language", ["ru", "en"])
def test_reference_subject_confirmation(language: Literal["ru", "en"]):
    reference = ReelReference(
        content_item_id=uuid4(),
        reference_identity="a" * 64,
        published_at=datetime.now(UTC),
        topic="Making a paper bookmark",
    )
    supplied = context().model_copy(update={"reel_reference": reference})
    preview = prepare_brief(supplied, language)
    assert "Making a paper bookmark" not in preview.concept
    assert supplied.topic not in preview.concept
    assert "topic" in preview.readiness.unresolved
    reference.topic_confirmed = True
    preview = prepare_brief(supplied, language)
    assert preview.concept == reference.topic
    assert reference.topic in preview.hook
    assert "topic" not in preview.readiness.unresolved
    assert preview.creator_context == supplied
    assert prepare_brief(context(), language).concept == context().topic


def test_typed_confirmation_cannot_invent_or_accept_blank_subject():
    identity = dict(
        content_item_id=uuid4(), reference_identity="a" * 64, published_at=datetime.now(UTC)
    )
    for invalid in (
        {"topic": "  ", "topic_confirmed": True},
        {"kind": "publication"},
        {"semantic_annotation_id": uuid4()},
        {"reference_identity": "not-an-identity"},
    ):
        with pytest.raises(ValidationError):
            ReelReference.model_validate({**identity, **invalid})
    assert CreatorContext().reel_reference is None
