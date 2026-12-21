"""Demo must reject owner/runtime targets before opening a database connection."""

import tempfile
from pathlib import Path

import pytest

from app.config import Settings
from app.dev import generation_demo


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"database_url": "postgresql+asyncpg://sb_demo@127.0.0.1:5432/owner"},
        {"temporal_target": "127.0.0.1:7233"},
        {"database_url": "postgresql+asyncpg://sb_demo@127.0.0.1:58435/other"},
    ],
)
def test_demo_rejects_non_disposable_or_non_opt_in_configuration(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str]
) -> None:
    with tempfile.TemporaryDirectory(prefix="sb-generation-demo-", dir="/tmp") as name:
        directory = Path(name).resolve()
        (directory / "synthetic-only").write_text("generation-demo-v1\n")
        monkeypatch.setenv("SB_DEMO_ROOT", str(directory))
        if overrides:
            monkeypatch.setenv("SB_SYNTHETIC_DEMO", "1")
        else:
            monkeypatch.delenv("SB_SYNTHETIC_DEMO", raising=False)
        settings = Settings().model_copy(
            update={
                "database_url": "postgresql+asyncpg://sb_demo@127.0.0.1:58435/generation_demo_disposable",
                "temporal_target": "127.0.0.1:58436",
                **overrides,
            }
        )
        monkeypatch.setattr(generation_demo, "get_settings", lambda: settings)
        with pytest.raises(RuntimeError, match="disposable"):
            generation_demo.guard()
