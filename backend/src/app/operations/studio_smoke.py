"""Explicit synthetic local Gemma smoke. Reads no database or provider credentials."""

import asyncio
import json
import tempfile
from pathlib import Path
from time import monotonic
from uuid import uuid4

from app.creator_studio.contracts import validate_references
from app.infrastructure.ollama_studio import MODEL, OllamaStudio
from app.infrastructure.studio_media import inspect_local_video
from app.infrastructure.studio_resource import studio_resource
from app.infrastructure.video_probe import run_video_tool


async def main() -> None:
    model = OllamaStudio("http://127.0.0.1:11434", timeout=300)
    async with studio_resource():
        initial: dict[str, object] = {
            "language": "ru",
            "note": "Хочу снять короткую смешную сценку о том, как забываю полить цветок.",
            "sources": [],
            "previous": None,
            "feedback": "",
        }
        started = monotonic()
        script, digest = await model.script(initial)
        generation_seconds = monotonic() - started
        validate_references(script, set(), set())
        started = monotonic()
        revised, edit_digest = await model.script(
            {
                **initial,
                "previous": script.model_dump(mode="json"),
                "feedback": "Без разговора с камерой. Ровно 20 секунд.",
            }
        )
        edit_seconds = monotonic() - started
        validate_references(revised, set(), set())
        with tempfile.TemporaryDirectory(prefix="studio-synthetic-smoke-") as temporary:
            video = Path(temporary) / "synthetic.mp4"
            await run_video_tool(
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x240:duration=3:rate=5",
                "-threads",
                "1",
                str(video),
                timeout_seconds=30,
            )
            observations, frames = await inspect_local_video(video, uuid4())
            started = monotonic()
            interpretation, vision_digest = await model.interpret(
                {
                    "language": "ru",
                    "source": {"caption": "Synthetic test card"},
                    "observations": observations,
                },
                frames,
            )
            vision_seconds = monotonic() - started
        print(
            json.dumps(
                {
                    "model": MODEL,
                    "digest": digest,
                    "generation_validated": True,
                    "generation_seconds": round(generation_seconds, 3),
                    "edit_seconds": round(edit_seconds, 3),
                    "vision_seconds": round(vision_seconds, 3),
                    "edit_validated": True,
                    "edit_duration": revised.duration_seconds,
                    "same_digest": digest == edit_digest == vision_digest,
                    "frames": len(frames),
                    "ocr_runtime": observations["ocr_runtime"],
                    "ocr_observed": bool(observations["ocr_complete"]),
                    "vision_schema_validated": bool(interpretation.visual_description),
                    "quality_reviewed": False,
                    "synthetic_only": True,
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
