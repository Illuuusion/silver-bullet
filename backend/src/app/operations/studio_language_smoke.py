"""Explicit synthetic RU/EN smoke, no database, login code or provider access."""

import asyncio
import json
import tempfile
from pathlib import Path
from time import monotonic
from uuid import uuid4

from app.config import get_settings
from app.infrastructure.studio_media import inspect_local_video
from app.infrastructure.studio_resource import studio_resource
from app.infrastructure.studio_speech import CONFIG_VERSION, MODEL_ID, MODEL_SHA256, StudioSpeech
from app.infrastructure.video_probe import run_video_tool
from app.infrastructure.whisper_cpp import FfmpegAudioExtractor


async def main() -> None:
    settings = get_settings()
    if not settings.creator_studio_speech_model_path:
        raise ValueError("Explicit multilingual Studio model path required")
    results: list[dict[str, object]] = []
    async with studio_resource():
        with tempfile.TemporaryDirectory(prefix="studio-language-smoke-") as temporary:
            root = Path(temporary)
            for language, voice, expected in (
                (
                    "ru",
                    "Milena",
                    "Сегодня я расскажу, как снять короткое видео. "
                    "Сначала придумайте историю. Затем проверьте свет и звук.",
                ),
                (
                    "en",
                    "Samantha",
                    "Today I will show you how to make a short video. "
                    "First write a story. Then check the light and sound.",
                ),
            ):
                source, audio = root / f"{language}.aiff", root / f"{language}.wav"
                await run_video_tool(
                    "say", "-v", voice, "-o", str(source), expected, timeout_seconds=30
                )
                await FfmpegAudioExtractor().extract(source, audio)
                started = monotonic()
                result = await StudioSpeech(
                    settings.stt_executable, settings.creator_studio_speech_model_path
                ).transcribe(audio, root / language)
                results.append(
                    {
                        "expected_language": language,
                        "detected_language": result.language,
                        "reference": expected,
                        "recognized": result.full_text,
                        "audio_seconds": str(result.input_duration_seconds),
                        "elapsed_seconds": round(monotonic() - started, 3),
                        "segment_count": len(result.segments),
                    }
                )
            title = root / "title.png"
            # AppKit uses installed Cyrillic fonts; Homebrew FFmpeg lacks drawtext.
            render = """ObjC.import('AppKit');
const image=$.NSImage.alloc.initWithSize($.NSMakeSize(640,360));
image.lockFocus;
$.NSColor.blackColor.setFill; $.NSRectFill($.NSMakeRect(0,0,640,360));
const attrs=$.NSMutableDictionary.alloc.init;
attrs.setObjectForKey($.NSFont.systemFontOfSize(32),$.NSFontAttributeName);
attrs.setObjectForKey($.NSColor.whiteColor,$.NSForegroundColorAttributeName);
$.NSString.stringWithString('Привет мир\\nПроверь свет и звук\\nHello world')
 .drawAtPointWithAttributes($.NSMakePoint(30,120),attrs);
image.unlockFocus;
const bitmap=$.NSBitmapImageRep.imageRepWithData(image.TIFFRepresentation);
const data=bitmap.representationUsingTypeProperties(
 $.NSBitmapImageFileTypePNG,$.NSDictionary.dictionary);
data.writeToFileAtomically(OUTPUT,true);""".replace("OUTPUT", json.dumps(str(title)))
            await run_video_tool("osascript", "-l", "JavaScript", "-e", render, timeout_seconds=30)
            video = root / "titles.mp4"
            await run_video_tool(
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-loop",
                "1",
                "-i",
                str(title),
                "-t",
                "3",
                "-r",
                "5",
                "-pix_fmt",
                "yuv420p",
                "-threads",
                "1",
                str(video),
                timeout_seconds=30,
            )
            started = monotonic()
            observations, frames = await inspect_local_video(video, uuid4())
            print(
                json.dumps(
                    {
                        "synthetic_only": True,
                        "model": MODEL_ID,
                        "model_sha256": MODEL_SHA256,
                        "config": CONFIG_VERSION,
                        "speech": results,
                        "ocr": observations,
                        "frames": len(frames),
                        "ocr_elapsed_seconds": round(monotonic() - started, 3),
                    },
                    ensure_ascii=False,
                )
            )


if __name__ == "__main__":
    asyncio.run(main())
