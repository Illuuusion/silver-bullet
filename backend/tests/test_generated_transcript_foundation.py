from decimal import Decimal
from typing import cast
from uuid import uuid4

import pytest

from app.content.transcripts import (
    ContentTranscriptValidationError,
    GeneratedTranscriptInput,
    GeneratedTranscriptUnitOfWork,
    RegisterGeneratedTranscript,
    TranscriptSegmentV1,
)


@pytest.mark.asyncio
async def test_generated_segments_require_monotonic_millisecond_timestamps() -> None:
    service = RegisterGeneratedTranscript(cast(GeneratedTranscriptUnitOfWork, object()))
    invalid = GeneratedTranscriptInput(
        asset_id=uuid4(), stt_version=1, model_id="model", config_version="config",
        language="en", text="hello", segments=(
            TranscriptSegmentV1(
                ordinal=0, start_seconds=Decimal("0.0001"),
                end_seconds=Decimal("0.800"), text="hello",
            ),
        ),
    )
    with pytest.raises(ContentTranscriptValidationError):
        await service.execute(invalid)
