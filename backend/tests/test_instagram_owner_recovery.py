"""Fresh OAuth can prepare an exact legacy match without authorizing any writes."""

from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest

from app.identity.contracts import IdentityConflict
from app.identity.instagram import InstagramRecoveryTarget, prepare_owner_recovery
from app.identity.security import new_secret
from app.social.application.errors import OAuthStateError
from test_instagram_auth import service


@pytest.mark.asyncio
async def test_prepare_recovery_uses_fresh_proof_without_login_or_persistence() -> None:
    auth, persistence, _ = service()
    binding = new_secret()
    started = await auth.start(binding)
    proof = await auth.verify(started.state, "test-proof", binding)
    target = InstagramRecoveryTarget(
        uuid4(), uuid4(), uuid4(), "test-app-id", "principal", "instagram-graph-user", "resource"
    )
    assert prepare_owner_recovery(proof, target, now=proof.verified_at) is target
    persistence.complete.assert_not_called()
    assert "test-short" not in repr(proof) and "principal" not in repr(target)
    with pytest.raises(OAuthStateError):
        await auth.verify(started.state, "test-proof", binding)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"issuer": "service-facebook-app"},
        {"issuer": None},
        {"subject": None},
        {"subject": "resource"},
        {"subject": "token-principal"},
        {"resource_id": "principal"},
        {"resource_id": "foreign-resource"},
        {"identifier_namespace": "provider-account"},
    ],
)
async def test_recovery_rejects_other_issuers_and_ambiguous_id_namespaces(
    change: dict[str, Any],
) -> None:
    auth, persistence, _ = service()
    binding = new_secret()
    started = await auth.start(binding)
    proof = await auth.verify(started.state, "test-proof", binding)
    target = InstagramRecoveryTarget(
        uuid4(), uuid4(), uuid4(), "test-app-id", "principal", "instagram-graph-user", "resource"
    )
    with pytest.raises(IdentityConflict):
        prepare_owner_recovery(proof, replace(target, **change), now=proof.verified_at)
    persistence.complete.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [timedelta(minutes=10, seconds=1), timedelta(seconds=-1)])
async def test_recovery_rejects_expired_or_future_proof(age: timedelta) -> None:
    auth, persistence, _ = service()
    binding = new_secret()
    started = await auth.start(binding)
    proof = await auth.verify(started.state, "test-proof", binding)
    target = InstagramRecoveryTarget(
        uuid4(), uuid4(), uuid4(), "test-app-id", "principal", "instagram-graph-user", "resource"
    )
    with pytest.raises(IdentityConflict):
        prepare_owner_recovery(proof, target, now=proof.verified_at + age)
    persistence.complete.assert_not_called()
