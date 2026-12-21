"""Creator-authored bookmarks; URL parsing is local and never resolves or fetches a URL."""

import re
from typing import Literal, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

Category = Literal["study", "work", "humor", "lifestyle", "creativity", "other"]
Platform = Literal["instagram", "tiktok"]
CATEGORIES = {
    "ru": ("Учёба", "Работа", "Юмор", "Образ жизни", "Творчество", "Другое"),
    "en": ("Study", "Work", "Humor", "Lifestyle", "Creativity", "Other"),
}
CATEGORY_IDS = ("study", "work", "humor", "lifestyle", "creativity", "other")


def publication_url(value: str) -> tuple[Platform, str, str]:
    if (
        not value.startswith("https://")
        or len(value) > 2048
        or re.search(r"[\s\\\x00-\x1f\x7f]", value)
    ):
        raise ValueError("Use a full HTTPS Instagram Reel or TikTok video link")
    parsed = urlsplit(value)
    if parsed.fragment:
        raise ValueError("Fragments are not supported")
    host = parsed.netloc.lower()
    if host in {"instagram.com", "www.instagram.com"}:
        match = re.fullmatch(r"/(reels?|p)/([A-Za-z0-9_-]{5,64})/?", parsed.path)
        if match:
            path = "p" if match[1] == "p" else "reel"
            return "instagram", match[2], f"https://www.instagram.com/{path}/{match[2]}/"
    if host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
        match = re.fullmatch(r"/@([A-Za-z0-9_.]{2,24})/video/([1-9][0-9]{14,24})/?", parsed.path)
        if match:
            return "tiktok", match[2], f"https://www.tiktok.com/@{match[1]}/video/{match[2]}"
    raise ValueError("Unsupported publication URL; short links must be expanded by the user")


class LibraryNote(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    category: Category = "other"
    topic: str = Field(default="", max_length=120)
    hashtags: list[str] = Field(default_factory=list, max_length=20)
    description: str = Field(default="", max_length=1500)
    technique: str = Field(default="", max_length=500)

    @field_validator("hashtags")
    @classmethod
    def tags(cls, values: list[str]) -> list[str]:
        tags = [value.strip().lstrip("#").casefold() for value in values]
        if any(not re.fullmatch(r"\w{1,64}", tag) for tag in tags):
            raise ValueError("Invalid hashtag")
        return list(dict.fromkeys(tags))


class SaveTrend(LibraryNote):
    url: str = Field(min_length=1, max_length=2048)

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        publication_url(value)
        return value


class EditTrend(LibraryNote):
    version: int = Field(ge=1)


class TrendIdea(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    language: Literal["ru", "en"]
    version: int = Field(ge=1)


class IdeaWriter(Protocol):
    async def save(self, note: str, language: Literal["ru", "en"]) -> dict[str, object]: ...


def creative_note(note: LibraryNote, language: Literal["ru", "en"]) -> str:
    category = CATEGORIES[language][CATEGORY_IDS.index(note.category)]
    topic = f"{category}: {note.topic}" if note.topic else category
    if language == "ru":
        return (
            f"Тема: {topic}\nМоё описание: {note.description}\n"
            f"Творческий приём: {note.technique}\n\n"
            "Создай оригинальный сценарий на основе моей идеи. "
            "Не воспроизводи чужой сценарий. Содержание оригинального видео неизвестно."
        )
    return (
        f"Topic: {topic}\nMy description: {note.description}\n"
        f"Creative technique: {note.technique}\n\n"
        "Create an original script from my idea. Do not reproduce someone else's script. "
        "The original video's content is unknown."
    )
