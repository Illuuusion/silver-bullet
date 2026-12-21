"""Synthetic diagnostics must never destroy an unrevoked service credential."""

from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.infrastructure.instagram_service_auth import FacebookServiceAuth, ServiceAuthError
from test_instagram_fresh import Store, Vault, config, debug
from test_instagram_hashtag_trends import NOW

# failure, operator error, projected connection state, confirmed deletion
FAILURES = [
    ("timeout", "transport_error", "active", False),
    ("429", "meta_rate_limit", "active", False),
    ("500", "meta_unavailable", "active", False),
    ("503", "meta_unavailable", "active", False),
    ("transient", "meta_unavailable", "active", False),
    ("rate_limit", "meta_rate_limit", "active", False),
    ("malformed", "invalid_response", "active", False),
    ("oversized", "invalid_response", "active", False),
    ("missing_scopes", "invalid_response", "active", False),
    ("permissions", "permissions_denied", "reconnect_required", False),
    ("app", "wrong_app_id", "reconnect_required", False),
    ("invalid", "reconnect_required", "reconnect_required", False),
    ("type", "reconnect_required", "reconnect_required", False),
    ("subject", "resource_mismatch", "reconnect_required", False),
    ("expired", "token_expired", "token_expired", False),
    ("data_expired", "token_expired", "token_expired", False),
    ("debug_190", "reconnect_required", "reconnect_required", False),
    ("app_458", "reconnect_required", "reconnect_required", False),
    ("page_timeout", "transport_error", "active", False),
    ("page_429", "meta_rate_limit", "active", False),
    ("page_503", "meta_unavailable", "active", False),
    ("page_transient", "meta_unavailable", "active", False),
    ("page_malformed", "invalid_response", "active", False),
    ("page_permissions", "permissions_denied", "reconnect_required", False),
    ("page_relationship", "resource_mismatch", "reconnect_required", False),
    ("page_190", "reconnect_required", "reconnect_required", False),
    ("page_463", "token_expired", "token_expired", False),
    ("page_458", "access_revoked", "access_revoked", True),
    ("revoked", "access_revoked", "access_revoked", True),
]


def diagnostic_response(failure: str, request: httpx.Request) -> httpx.Response:
    """Every possible HTTP request terminates here; there is no network fallback."""
    page = request.url.path.endswith(config().page_id)
    if failure.startswith("page_"):
        failure = failure.removeprefix("page_") if page else ""
    elif page:
        failure = ""
    if failure == "timeout":
        raise httpx.ReadTimeout("raw-secret-must-not-escape", request=request)
    if failure == "503":
        return httpx.Response(503, content=b"<html>Meta unavailable</html>")
    if failure in {"429", "500"}:
        # Even an auth-looking body on a temporary HTTP failure cannot revoke access.
        return httpx.Response(int(failure), json={"error": {"code": 190, "error_subcode": 458}})
    if failure == "transient":
        return httpx.Response(
            400, json={"error": {"code": 190, "error_subcode": 458, "is_transient": True}}
        )
    if failure == "rate_limit":
        return httpx.Response(400, json={"error": {"code": 4}})
    if failure == "malformed":
        return httpx.Response(200, content=b"invalid-json raw-secret-must-not-escape")
    if failure == "oversized":
        return httpx.Response(200, content=b"x" * 64_001)
    if failure in {"debug_190", "190", "app_458", "463", "458"}:
        subcode = {"app_458": 458, "458": 458, "463": 463}.get(failure)
        return httpx.Response(400, json={"error": {"code": 190, "error_subcode": subcode}})
    if page:
        if failure == "permissions":
            return httpx.Response(403, json={"error": {"code": 10}})
        return httpx.Response(
            200,
            json={
                "id": config().page_id,
                "instagram_business_account": {
                    "id": "wrong" if failure == "relationship" else config().ig_user_id
                },
            },
        )
    variants: dict[str, dict[str, Any]] = {
        "missing_scopes": {"scopes": None},
        "permissions": {"scopes": []},
        "app": {"app_id": "wrong"},
        "invalid": {"is_valid": False},
        "type": {"type": "PAGE"},
        "subject": {"user_id": "654321"},
        "expired": {"expires_at": int(NOW.timestamp())},
        "data_expired": {"data_access_expires_at": int(NOW.timestamp())},
        "revoked": {"is_valid": False, "error": {"code": 190, "error_subcode": 458}},
    }
    return httpx.Response(200, json={"data": debug(**variants.get(failure, {}))})


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason,state,deleted", FAILURES)
async def test_check_preserves_credentials_unless_revocation_is_confirmed(
    failure: str,
    reason: str,
    state: str,
    deleted: bool,
) -> None:
    store, vault = Store(), Vault()
    reference = await vault.store("synthetic-service-secret")
    unrelated = await vault.store("synthetic-user-secret")
    auth = FacebookServiceAuth(
        config(),
        store,
        vault,
        transport=httpx.MockTransport(lambda req: diagnostic_response(failure, req)),
    )
    saved = {**debug_metadata(), "vault_reference": reference}
    await store.cache(auth.key, saved, NOW + timedelta(days=90))
    with pytest.raises(ServiceAuthError, match="^" + reason + "$"):
        await auth.check(NOW)
    current = await store.cached(auth.key, NOW)
    assert current and current["checked_at"] == saved["checked_at"]
    assert current["reason"] == reason
    assert (await auth.status(NOW))["state"] == state
    assert await vault.retrieve(unrelated) == "synthetic-user-secret"
    if deleted:
        assert "vault_reference" not in current and await vault.retrieve(reference) is None
    else:
        assert current["vault_reference"] == reference
        assert await vault.retrieve(reference) == "synthetic-service-secret"
        # Diagnostic blocking does not make the retained credential impossible to recheck.
        auth.transport = httpx.MockTransport(lambda req: diagnostic_response("", req))
        if reason != "token_expired":
            assert (await auth.check(NOW)).get_secret_value() == "synthetic-service-secret"
            assert (await auth.status(NOW))["reason"] is None


def debug_metadata() -> dict[str, Any]:
    from app.infrastructure.instagram_service_auth import inspect_token

    return inspect_token(debug(), config().app_id, NOW)


@pytest.mark.asyncio
async def test_expiry_and_unreadable_vault_preserve_credentials_without_http() -> None:
    store, vault = Store(), Vault()
    reference = await vault.store("synthetic-secret")

    def forbidden(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("Local failure must not contact Meta")

    auth = FacebookServiceAuth(config(), store, vault, transport=httpx.MockTransport(forbidden))
    saved = {**debug_metadata(), "vault_reference": reference, "expires_at": NOW.isoformat()}
    await store.cache(auth.key, saved, NOW + timedelta(days=90))
    with pytest.raises(ServiceAuthError, match="token_expired"):
        await auth.check(NOW)
    assert await vault.retrieve(reference) == "synthetic-secret"
    await store.cache(
        auth.key, {**debug_metadata(), "vault_reference": "missing"}, NOW + timedelta(days=90)
    )
    with pytest.raises(ServiceAuthError, match="vault_unavailable"):
        await auth.check(NOW)
    assert await vault.retrieve(reference) == "synthetic-secret"


@pytest.mark.asyncio
async def test_failed_diagnostic_never_renews_health_freshness() -> None:
    store, vault = Store(), Vault()
    auth = FacebookServiceAuth(
        config(),
        store,
        vault,
        transport=httpx.MockTransport(lambda req: diagnostic_response("503", req)),
    )
    checked = (NOW - timedelta(hours=25)).isoformat()
    await store.cache(
        auth.key,
        {
            **debug_metadata(),
            "checked_at": checked,
            "vault_reference": await vault.store("fixture"),
        },
        NOW + timedelta(days=90),
    )
    with pytest.raises(ServiceAuthError, match="meta_unavailable"):
        await auth.check(NOW)
    status = await auth.status(NOW)
    assert status["checked_at"] == checked and status["state"] == "reconnect_required"
    assert status["reason"] == "meta_unavailable"
