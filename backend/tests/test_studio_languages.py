"""Studio language boundaries must preserve missingness and the legacy producer."""

from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from app.config import Settings
from app.infrastructure.studio_media import inspect_local_video
from app.infrastructure.studio_speech import StudioSpeech, parse_studio_speech
from app.infrastructure.whisper_cpp import (
    SpeechRuntimeConfigurationError,
    SpeechRuntimeOutputError,
    parse_whisper_json,
)
from test_whisper_producer_contract import raw_output


@pytest.mark.parametrize("language", ["ru", "en"])
def test_detected_language_and_translation_contract(language: str) -> None:
    payload = raw_output()
    payload["params"] = {"language": "auto", "translate": False}
    payload["result"] = {"language": language}
    result = parse_studio_speech(payload, Decimal(12))
    assert result.language == language and result.input_duration_seconds == 12
    with pytest.raises(SpeechRuntimeOutputError):
        parse_whisper_json(payload)  # legacy identity still strictly English
    payload["params"] = {"language": "auto", "translate": True}
    with pytest.raises(SpeechRuntimeOutputError):
        parse_studio_speech(payload, Decimal(12))


def test_studio_rejects_an_english_only_or_other_unpinned_model(tmp_path: Path) -> None:
    model = tmp_path / "tiny.en.bin"
    model.write_bytes(b"wrong model")
    with pytest.raises(SpeechRuntimeConfigurationError, match="checksum"):
        StudioSpeech("true", model)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing_rus", "frame_failed", "blank", "cyrillic"])
async def test_ocr_missing_language_or_failed_frame_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from types import SimpleNamespace

    async def probe(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(duration_seconds="3", has_video_stream=True, has_audio_stream=False)

    async def run(executable: str, *args: str, **kwargs: Any) -> tuple[str, str]:
        if executable == "ffmpeg":
            Path(args[-1]).write_bytes(b"frame")
            return "", ""
        if "--version" in args:
            return "tesseract test", ""
        if "--list-langs" in args:
            return "eng\n" if failure == "missing_rus" else "eng\nrus\n", ""
        assert args[args.index("-l") + 1] == "rus+eng"
        if failure == "frame_failed":
            raise RuntimeError("private diagnostic")
        return "" if failure == "blank" else "Привет мир", ""

    monkeypatch.setattr("app.infrastructure.studio_media.FfprobeVideoProbe.inspect", probe)
    monkeypatch.setattr("app.infrastructure.studio_media.run_video_tool", run)
    monkeypatch.setattr("app.infrastructure.studio_media.get_settings", lambda: Settings())
    observations, frames = await inspect_local_video(tmp_path / "source.mp4", uuid4())
    assert len(frames) == 6
    rows = cast(list[dict[str, Any]], observations["frames"])
    if failure in {"missing_rus", "frame_failed"}:
        assert observations["ocr_complete"] is False
        assert all(row["ocr_text"] is None and row["ocr_error"] for row in rows)
    else:
        assert observations["ocr_complete"] is True
        assert all(row["ocr_state"] == "observed" for row in rows)
        assert all(row["ocr_text"] == ("" if failure == "blank" else "Привет мир") for row in rows)
