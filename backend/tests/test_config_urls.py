from pathlib import Path

import pytest
from pydantic import ValidationError
from pytest import MonkeyPatch

from app.config import Settings


def test_runtime_url_defaults_are_plain_and_usable(monkeypatch: MonkeyPatch) -> None:
    # Defaults must be independent of the verification runner and local dotenv files.
    for name in Settings.model_fields:
        monkeypatch.delenv(f"APP_{name.upper()}", raising=False)
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    assert settings.ollama_base_url == "http://localhost:11434"
    assert settings.ollama_timeout_seconds == 120.0
    assert settings.media_analysis_timeout_seconds == 30.0
    assert settings.media_analysis_deadline_seconds == 60.0
    assert settings.s3_endpoint_url == "http://localhost:9000"
    assert settings.media_download_max_bytes == 100 * 1024 * 1024
    assert settings.instagram_token_url == "https://api.instagram.com/oauth/access_token"
    assert settings.instagram_graph_base_url == "https://graph.instagram.com"
    assert settings.database_url == "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres"
    assert settings.redis_url == "redis://localhost:6379/0"
    for value in (
        settings.ollama_base_url,
        settings.s3_endpoint_url,
        settings.instagram_token_url,
        settings.instagram_graph_base_url,
        settings.database_url,
        settings.redis_url,
    ):
        assert not value.startswith(("[http", "[https"))
        assert "](" not in value


def test_url_environment_overrides_remain_plain(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("APP_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("APP_INSTAGRAM_GRAPH_BASE_URL", "https://graph.example.test")

    settings = Settings()

    assert settings.ollama_base_url == "http://127.0.0.1:11434"
    assert settings.instagram_graph_base_url == "https://graph.example.test"


def test_blank_media_analysis_root_is_disabled(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("APP_MEDIA_ANALYSIS_LOCAL_ROOT", "")

    assert Settings().media_analysis_local_root is None


def test_media_analysis_timeouts_require_positive_values(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("APP_MEDIA_ANALYSIS_DEADLINE_SECONDS", "45")
    assert Settings().media_analysis_deadline_seconds == 45.0

    monkeypatch.setenv("APP_MEDIA_ANALYSIS_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValidationError):
        Settings()

    monkeypatch.setenv("APP_MEDIA_ANALYSIS_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("APP_MEDIA_ANALYSIS_DEADLINE_SECONDS", "0")
    with pytest.raises(ValidationError):
        Settings()


def test_environment_example_has_no_markdown_runtime_urls() -> None:
    content = (Path(__file__).parents[2] / ".env.example").read_text()
    for line in content.splitlines():
        if "_URL=" in line or "_ENDPOINT=" in line or "_TARGET=" in line:
            assert "](" not in line
            assert "=[http" not in line
            assert "=[https" not in line
