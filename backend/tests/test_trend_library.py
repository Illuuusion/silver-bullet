"""Adversarial URL cases and the authored-only Generation projection."""

import pytest
from pydantic import ValidationError

from app.trends.library import LibraryNote, SaveTrend, creative_note, publication_url

VALID_URLS = [
    ("https://www.instagram.com/reel/SBtest_001/?igsh=synthetic", "instagram", "SBtest_001"),
    ("https://instagram.com/reel/AbC_-123", "instagram", "AbC_-123"),
    (
        "https://www.tiktok.com/@synthetic.creator/video/7400000000000000001?lang=en",
        "tiktok",
        "7400000000000000001",
    ),
    ("https://m.tiktok.com/@synthetic/video/7400000000000000002/", "tiktok", "7400000000000000002"),
]
VALID_URLS.append(("https://www.instagram.com/p/SBtest001/", "instagram", "SBtest001"))
INVALID_URLS = [
    "http://www.instagram.com/reel/SBtest001/",
    "javascript:alert(1)",
    "https://127.0.0.1/reel/SBtest001/",
    "https://[::1]/reel/SBtest001/",
    "https://169.254.169.254/latest/meta-data/",
    "file:///etc/passwd",
    "https://instagram.com.evil.invalid/reel/SBtest001/",
    "https://evil.invalid/?url=https://instagram.com/reel/SBtest001/",
    "https://instagram.com@127.0.0.1/reel/SBtest001/",
    "https://user:password@instagram.com/reel/SBtest001/",
    "https://www.instagram.com:443/reel/SBtest001/",
    "https://www.instagram.com./reel/SBtest001/",
    "https://www.instagram.com\\@127.0.0.1/reel/SBtest001/",
    "https://www.instagram.com/reel/SBtest001/\n",
    "https://www.instagram.com/reel/a/",
    "https://www.instagram.com/p/SBtest001/extra/",
    "https://www.instagram.com/reels/",
    "https://www.instagram.com/reels/SBtest001/extra/",
    "https://www.instagram.com/reel/%2e%2e/",
    "https://www.instagram.com/reel/SBtest001/../../",
    "https://www.instagram.com/reel/SBtest001/#https://localhost",
    "https://vm.tiktok.com/synthetic/",
    "https://vt.tiktok.com/synthetic/",
    "https://www.tiktok.com/@synthetic/video/not-an-id",
    "https://www.tiktok.com/@synthetic/video/123",
    "https://www.tiktok.com/@synthetic/photo/7400000000000000001",
    "https://www.youtube.com/watch?v=SBdemo00000",
    "//instagram.com/reel/SBtest001/",
]


@pytest.mark.parametrize("url,platform,post", VALID_URLS)
def test_full_publication_links(url: str, platform: str, post: str) -> None:
    found_platform, found_post, canonical = publication_url(url)
    assert (found_platform, found_post) == (platform, post)
    assert "?" not in canonical
    assert SaveTrend(url=url).url == url


@pytest.mark.parametrize("host", ["instagram.com", "www.instagram.com", "WWW.INSTAGRAM.COM"])
@pytest.mark.parametrize("path", ["reel", "reels"])
@pytest.mark.parametrize("suffix", ["", "/", "/?igsh=synthetic"])
def test_instagram_copied_reel_aliases(host: str, path: str, suffix: str) -> None:
    url = f"https://{host}/{path}/DffDw5-xDjO{suffix}"
    assert publication_url(url) == (
        "instagram",
        "DffDw5-xDjO",
        "https://www.instagram.com/reel/DffDw5-xDjO/",
    )
    assert SaveTrend(url=url).url == url


@pytest.mark.parametrize("url", INVALID_URLS)
def test_rejects_unsafe_or_nonpublication_urls(url: str) -> None:
    with pytest.raises(ValueError):
        publication_url(url)
    # Whitespace around user input is deliberately trimmed by the DTO.
    if not url.endswith("\n"):
        with pytest.raises(ValidationError):
            SaveTrend(url=url)


@pytest.mark.parametrize("language", ["ru", "en"])
def test_generation_projection_contains_only_authored_idea(language: str) -> None:
    note = LibraryNote(
        category="study",
        topic="My exams",
        description="My original example",
        technique="Contrast",
        hashtags=["DO_NOT_SEND"],
    )
    output = creative_note(note, "ru" if language == "ru" else "en")
    assert all(value in output for value in (note.topic, note.description, note.technique))
    assert "do_not_send" not in output and "https" not in output
    assert "original" in output.lower() if language == "en" else "оригинальный" in output


def test_bounded_strict_note_and_normalized_tags() -> None:
    assert LibraryNote(hashtags=["#Study", "study", "#Учёба"]).hashtags == ["study", "учёба"]
    for extra in (
        {"creator_id": "foreign"},
        {"platform": "youtube"},
        {"transcript": "foreign text"},
        {"description": "x" * 1501},
        {"hashtags": ["bad/tag"]},
        {"topic": 5},
    ):
        with pytest.raises(ValidationError):
            SaveTrend.model_validate({"url": VALID_URLS[0][0], **extra})
