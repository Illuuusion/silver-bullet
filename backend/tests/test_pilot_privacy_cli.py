"""Offline CLI admission/configuration and private-export failure boundaries."""

import sys
from pathlib import Path
from uuid import uuid4

import pytest

from app.config import Settings
from app.operations import pilot_privacy
from test_pilot_access import pilot_settings


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["export", "delete"])
async def test_cli_requires_quiescence_acknowledgement(
    action: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["pilot_privacy", action, "owner", "--expected-user-id", str(uuid4())]
    )
    with pytest.raises(SystemExit) as result:
        await pilot_privacy.main()
    assert result.value.code == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings",
    [
        Settings(_env_file=None),  # pyright: ignore[reportCallIssue]
        pilot_settings(
            database_url="postgresql+asyncpg://synthetic:synthetic@foreign.invalid/synthetic"
        ),
    ],
)
async def test_cli_rejects_nonpilot_or_remote_database(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pilot_privacy",
            "delete",
            "owner",
            "--expected-user-id",
            str(uuid4()),
            "--offline-confirmed",
        ],
    )
    monkeypatch.setattr(pilot_privacy, "get_settings", lambda: settings)
    with pytest.raises(SystemExit) as result:
        await pilot_privacy.main()
    assert result.value.code == 2


def test_failed_export_removes_partial_private_file(tmp_path: Path) -> None:
    path = tmp_path / "partial.json"
    circular: dict[str, object] = {}
    circular["loop"] = circular
    with pytest.raises(ValueError, match="Circular"):
        pilot_privacy.write_private_export(path, circular)
    assert not path.exists()
