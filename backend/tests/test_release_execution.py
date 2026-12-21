"""Отказы policy до подключения к БД или Temporal."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.workflows.release_execution import MediaExecutionPolicy, MediaGrant, load_policy


def grant(**changes: object) -> MediaGrant:
    return MediaGrant.model_validate(
        dict(
            event_id=uuid4(),
            event_type="media.ocr.requested",
            owner_id=uuid4(),
            account_id=uuid4(),
            asset_id=uuid4(),
            generation=1,
            source_revision=1,
            source_sha256="a" * 64,
        )
        | changes
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"generation": 0},
        {"generation": True},
        {"generation": "1"},
        {"source_revision": 0},
        {"source_sha256": "x" * 64},
        {"source_sha256": None},
        {"event_type": "social.recent_import.requested"},
        {"unknown": "field"},
    ],
)
def test_incomplete_or_unsafe_grants_are_rejected(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        grant(**changes)


def test_empty_expired_or_future_policy_denies_everything() -> None:
    now = datetime.now(UTC)
    policy = MediaExecutionPolicy(
        version=1, not_before=now, expires_at=now + timedelta(hours=1), grants=(grant(),)
    )
    for candidate, time in (
        (policy.model_copy(update={"grants": ()}), now),
        (policy, now - timedelta(seconds=1)),
        (policy, now + timedelta(hours=1)),
    ):
        assert str(candidate.predicate(time).compile(dialect=postgresql.dialect())) == "false"


def test_private_regular_policy_is_required_and_reloaded(tmp_path: Path) -> None:
    file = tmp_path / "policy.json"
    with pytest.raises(FileNotFoundError):
        load_policy(file)
    now = datetime.now(UTC)
    policy = MediaExecutionPolicy(
        version=1, not_before=now, expires_at=now + timedelta(hours=1), grants=()
    )
    file.write_text(policy.model_dump_json())
    file.chmod(0o644)
    with pytest.raises(ValueError):
        load_policy(file)
    file.chmod(0o600)
    assert load_policy(file) == policy
    link = tmp_path / "link"
    link.symlink_to(file)
    with pytest.raises(OSError):
        load_policy(link)
    file.write_text("{broken}")
    with pytest.raises(ValidationError):
        load_policy(file)
