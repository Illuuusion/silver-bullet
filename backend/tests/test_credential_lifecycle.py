"""Provider age/expiry requirements are separate from our conservative policy."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.social.application.credential_lifecycle import (
    CredentialKind,
    CredentialLifetime,
    CredentialRefreshPolicy,
    RefreshState,
)

ISSUED = datetime(2026, 10, 6, tzinfo=UTC)
LIFETIME = CredentialLifetime(
    kind=CredentialKind.LONG_LIVED, issued_at=ISSUED, expires_at=ISSUED + timedelta(days=60)
)
POLICY = CredentialRefreshPolicy(minimum_age=timedelta(hours=24))


def test_minimum_provider_age_is_not_our_scheduled_refresh_day() -> None:
    for age in (
        timedelta(),
        timedelta(hours=23, minutes=59),
        timedelta(hours=24),
        timedelta(days=44),
    ):
        plan = POLICY.plan(LIFETIME, now=ISSUED + age)
        assert plan.state == RefreshState.WAITING
        assert plan.next_attempt_at == ISSUED + timedelta(days=45)
    assert POLICY.plan(LIFETIME, now=ISSUED + timedelta(days=45)).state == RefreshState.DUE


def test_minimum_age_enforced_even_with_large_lead_window() -> None:
    policy = replace(POLICY, refresh_lead=timedelta(days=60))
    assert policy.plan(LIFETIME, now=ISSUED + timedelta(hours=23)).state == RefreshState.WAITING
    assert policy.plan(LIFETIME, now=ISSUED + timedelta(hours=24)).state == RefreshState.DUE


@pytest.mark.parametrize("age", [timedelta(days=60), timedelta(days=61)])
def test_expiry_never_schedules_refresh(age: timedelta) -> None:
    plan = POLICY.plan(LIFETIME, now=ISSUED + age)
    assert plan.state == RefreshState.RECONNECT_REQUIRED and plan.next_attempt_at is None


def test_short_token_and_insufficient_remaining_lifetime_require_reconnect() -> None:
    assert (
        POLICY.plan(replace(LIFETIME, kind=CredentialKind.SHORT_LIVED), now=ISSUED).state
        == RefreshState.RECONNECT_REQUIRED
    )
    assert (
        POLICY.plan(replace(LIFETIME, expires_at=ISSUED + timedelta(hours=24)), now=ISSUED).state
        == RefreshState.RECONNECT_REQUIRED
    )


def test_failed_refresh_preserves_valid_lifetime_and_has_bounded_retry() -> None:
    now = ISSUED + timedelta(days=45)
    plan = POLICY.plan(LIFETIME, now=now, last_failure_at=now)
    assert plan.state == RefreshState.RECOVERABLE_FAILURE
    assert plan.next_attempt_at == now + timedelta(hours=6)
    assert (
        POLICY.plan(LIFETIME, now=now + timedelta(hours=6), last_failure_at=now).state
        == RefreshState.DUE
    )
    assert LIFETIME.expires_at == ISSUED + timedelta(days=60)
    late = LIFETIME.expires_at - timedelta(hours=1)
    plan = POLICY.plan(LIFETIME, now=late, last_failure_at=late)
    assert plan.state == RefreshState.RECOVERABLE_FAILURE and plan.next_attempt_at is None
    assert (
        POLICY.plan(LIFETIME, now=LIFETIME.expires_at, last_failure_at=late).state
        == RefreshState.RECONNECT_REQUIRED
    )


def test_naive_or_invalid_times_rejected() -> None:
    with pytest.raises(ValueError):
        replace(LIFETIME, expires_at=ISSUED)
    with pytest.raises(ValueError):
        POLICY.plan(LIFETIME, now=ISSUED.replace(tzinfo=None))
    for age in (timedelta(), timedelta(hours=23)):
        with pytest.raises(ValueError):
            replace(POLICY, minimum_age=age)
