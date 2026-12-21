"""Privacy boundaries, lifecycle evidence and explicit operator authority."""

import asyncio
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes import instagram_contract_probe as routes
from app.config import get_settings
from app.dev.instagram_identity_stability import (
    FIELDS,
    MAX_DIAGNOSTICS,
    InstagramIdentityStability,
    Phase,
    PrivateDiagnosticStore,
    comparable,
    evidence_for,
)
from app.identity.security import new_secret
from app.infrastructure.platforms.instagram.contract_probe import PrivateIdentityObservation
from app.social.application.errors import OAuthStateError
from test_instagram_contract_probe import ORIGIN, SCOPES, service, settings


def diagnostic(*, changed: bool = False, failed: bool = False):
    contract, states, _ = service()
    calls: list[str] = []
    runs = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal runs
        calls.append(request.url.path)
        if request.method == "POST":
            runs += 1
            if failed:
                return httpx.Response(400, json={"error": {"message": "RAW-PRIVATE-ERROR"}})
            return httpx.Response(
                200,
                json={
                    "access_token": "RAW-TOKEN",
                    "user_id": "RAW-TOKEN-ID",
                    "permissions": SCOPES.split(","),
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "RAW-PROFILE-ID-CHANGED" if changed and runs > 1 else "RAW-PROFILE-ID",
                "user_id": "RAW-TOKEN-ID",
                "username": "RAW-NAME",
            },
        )

    contract.provider.transport = httpx.MockTransport(provider)
    store = PrivateDiagnosticStore()
    return InstagramIdentityStability(contract, store), store, states, calls


async def run(probe: InstagramIdentityStability, binding: str) -> dict[str, object]:
    url = await probe.start(binding)
    state = parse_qs(urlsplit(url).query)["state"][0]
    return await probe.complete(state, "private-code", binding)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_all_phases_equality_only_no_raw_identifiers_or_surrogates(
    caplog: pytest.LogCaptureFixture,
    changed: bool,
):
    probe, store, states, calls = diagnostic(changed=changed)
    binding = new_secret()
    caplog.set_level("INFO")
    for phase in Phase:
        entry = store.advance(binding, phase)
        url = await probe.start(binding)
        state = parse_qs(urlsplit(url).query)["state"][0]
        proof = await states.consume(state, now=datetime.now(UTC))
        assert proof is not None
        assert proof.creator_id.int == 0
        assert proof.user_id is proof.session_id is proof.connection_id is None
        serialized = json.dumps(asdict(proof), default=str)
        assert "RAW-" not in serialized
        await states.create(proof)
        result = await probe.complete(state, "private-code", binding)
        output = json.dumps(result)
        for forbidden in ("RAW-", "private-code", state, binding, "test-private-secret"):
            assert forbidden not in output
            assert forbidden not in caplog.text
            assert forbidden not in repr(entry)
            assert forbidden.encode() not in (entry.baseline or b"")
            assert forbidden.encode() not in (entry.previous or b"")
        latest = entry.evidence[-1]
        assert set(latest.fields) == set(FIELDS)
        assert all(value is None or type(value) is bool for value in latest.comparisons.values())
        assert latest.comparisons["token_user_id_equals_profile_id"] is False
        assert latest.comparisons["token_user_id_equals_profile_user_id"] is True
        if phase == Phase.INITIAL_AUTH:
            assert latest.comparisons["profile_id_same_as_baseline"] is None
        else:
            assert latest.comparisons["profile_id_same_as_baseline"] is not changed
            assert latest.comparisons["profile_user_id_same_as_baseline"] is True
            assert latest.comparisons["token_user_id_same_as_baseline"] is True
        if phase == Phase.REPEAT_AUTH:
            assert latest.comparisons["profile_id_same_as_previous_run"] is not changed
        if phase == Phase.RECONNECT:
            assert latest.comparisons["profile_id_same_as_previous_run"] is True
        assert not entry.pending
        assert result["long_lived_token"] == result["refresh"] == "NOT TESTED"
    assert len(calls) == 10  # Exactly one short exchange and one /me per phase.


def test_types_missing_and_malformed_ids_are_unknown_and_username_is_not_identity():
    observation = PrivateIdentityObservation(
        {
            "token_response_user_id": 123,
            "profile_id": "123",
            "profile_user_id": True,
            "username": "new-private-name",
        },
        True,
    )
    result = evidence_for(
        Phase.USERNAME_RENAME,
        observation,
        {"profile_id": "123", "username": "old-private-name"},
        {},
    )
    assert result.fields["token_response_user_id"] == {"present": True, "json_type": "number"}
    assert result.comparisons["token_user_id_equals_profile_id"] is True
    assert result.comparisons["profile_id_equals_profile_user_id"] is None
    assert result.comparisons["username_changed"] is True
    assert result.comparisons["profile_id_same_as_baseline"] is True
    assert "private-name" not in json.dumps(asdict(result))
    malformed: tuple[object, ...] = (None, False, 1.0, [], {}, "", -1, 10**513)
    for value in malformed:
        assert comparable({"id": value}, "id") is None
    absent = evidence_for(Phase.INITIAL_AUTH, PrivateIdentityObservation({}), {}, {})
    assert all(value is None for value in absent.comparisons.values())
    assert all(not field["present"] for field in absent.fields.values())


@pytest.mark.asyncio
async def test_explicit_selection_order_pending_and_retry_after_failure():
    probe, store, _, calls = diagnostic()
    binding = new_secret()
    with pytest.raises(OAuthStateError):
        await probe.start(binding)
    with pytest.raises(OAuthStateError):
        store.advance(binding, Phase.REPEAT_AUTH)
    store.advance(binding, Phase.INITIAL_AUTH)
    with pytest.raises(OAuthStateError):
        store.advance(binding, Phase.RECONNECT)
    url = await probe.start(binding)
    with pytest.raises(OAuthStateError):
        await probe.start(binding)
    with pytest.raises(OAuthStateError):
        store.advance(binding, Phase.REPEAT_AUTH)
    state = parse_qs(urlsplit(url).query)["state"][0]
    results = await asyncio.gather(
        *(probe.complete(state, "private-code", binding) for _ in range(4)), return_exceptions=True
    )
    assert sum(isinstance(value, dict) for value in results) == 1
    assert sum(isinstance(value, OAuthStateError) for value in results) == 3
    with pytest.raises(OAuthStateError):
        await probe.start(binding)  # Completion never auto-selects the next phase.
    with pytest.raises(OAuthStateError):
        store.advance(binding, Phase.RECONNECT)
    assert len(calls) == 2
    failed, failed_store, _, _ = diagnostic(failed=True)
    failed_store.advance(binding, Phase.INITIAL_AUTH)
    await run(failed, binding)
    assert failed_store.get(binding).completed == []
    assert failed_store.get(binding).baseline is None
    await run(failed, binding)  # Same phase retry is allowed.


@pytest.mark.asyncio
async def test_browser_isolation_restart_expiry_reset_and_capacity():
    probe, store, _, _ = diagnostic()
    binding = new_secret()
    entry = store.advance(binding, Phase.INITIAL_AUTH)
    await run(probe, binding)
    with pytest.raises(OAuthStateError):
        store.get(new_secret())
    with pytest.raises(OAuthStateError):
        PrivateDiagnosticStore().get(binding)
    entry.expires_at = 0
    with pytest.raises(OAuthStateError):
        store.get(binding)
    entry = store.advance(binding, Phase.INITIAL_AUTH)
    store._expire(next(iter(store._entries)), entry.expires_at)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(OAuthStateError):
        store.get(binding)
    for _ in range(MAX_DIAGNOSTICS):
        store.advance(new_secret(), Phase.INITIAL_AUTH)
    with pytest.raises(OAuthStateError):
        store.advance(new_secret(), Phase.INITIAL_AUTH)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid", ["instagram_login", "connect", "instagram_identity_stability:RECONNECT"]
)
async def test_foreign_phase_purpose_is_consumed_without_http(invalid: str):
    probe, store, states, calls = diagnostic()
    binding = new_secret()
    store.advance(binding, Phase.INITIAL_AUTH)
    state = parse_qs(urlsplit(await probe.start(binding)).query)["state"][0]
    proof = await states.consume(state, now=datetime.now(UTC))
    assert proof
    await states.create(replace(proof, purpose=invalid))
    with pytest.raises(OAuthStateError):
        await probe.complete(state, "private-code", binding)
    assert not calls


@pytest.mark.asyncio
async def test_routes_no_auto_selection_origin_explicit_phase_and_no_sessions(
    monkeypatch: pytest.MonkeyPatch,
):
    probe, store, _, calls = diagnostic()
    monkeypatch.setattr(routes, "diagnostic_store", store)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_contract_probe] = lambda: probe.contract
    app.dependency_overrides[get_settings] = lambda: settings()
    prefix = "/api/v1/auth/instagram-contract-probe/identity/"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=ORIGIN) as browser:
        status = await browser.get(prefix + "status")
        assert status.json()["current_phase"] is None
        assert not store._entries  # pyright: ignore[reportPrivateUsage]
        assert status.headers["cache-control"] == "private, no-store"
        assert (
            await browser.post(prefix + "advance", json={"phase": "INITIAL_AUTH"})
        ).status_code == 403
        headers = {"Origin": ORIGIN}
        assert (await browser.post(prefix + "start", headers=headers)).status_code == 400
        invalid = await browser.post(
            prefix + "advance", headers=headers, json={"phase": "RAW-PRIVATE"}
        )
        assert invalid.status_code == 400 and "RAW-PRIVATE" not in invalid.text
        selected = await browser.post(
            prefix + "advance", headers=headers, json={"phase": "INITIAL_AUTH"}
        )
        assert selected.status_code == 200
        assert "HttpOnly" in selected.headers["set-cookie"]
        assert "Secure" in selected.headers["set-cookie"]
        assert "superapp_session" not in selected.headers["set-cookie"]
        started = await browser.post(prefix + "start", headers=headers)
        authorization_url: str = started.json()["authorization_url"]
        state = parse_qs(urlsplit(authorization_url).query)["state"][0]
        assert (await browser.get(prefix + "complete")).status_code == 405 and not calls
        completed = await browser.post(
            prefix + "complete", headers=headers, json={"state": state, "code": "private-code"}
        )
        assert completed.status_code == 200
        assert completed.json()["completed_phases"] == ["INITIAL_AUTH"]
        assert "set-cookie" not in completed.headers
        assert "RAW-" not in completed.text
        assert (await browser.post(prefix + "start", headers=headers)).status_code == 400
        assert (
            await browser.post(prefix + "advance", headers=headers, json={"phase": "RECONNECT"})
        ).status_code == 400
        assert (await browser.post(prefix + "reset", headers=headers)).status_code == 200
        assert (await browser.get(prefix + "status")).json()["current_phase"] is None
        assert not store._entries  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_all_identity_routes_runtime_guard_production(monkeypatch: pytest.MonkeyPatch):
    from app.config import Settings

    probe, store, _, calls = diagnostic()
    monkeypatch.setattr(routes, "diagnostic_store", store)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_contract_probe] = lambda: probe.contract
    app.dependency_overrides[get_settings] = lambda: Settings.model_construct(
        environment="production"
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=ORIGIN) as browser:
        for method, endpoint in (
            ("GET", "status"),
            ("POST", "advance"),
            ("POST", "start"),
            ("POST", "complete"),
            ("POST", "reset"),
        ):
            result = await browser.request(
                method, "/api/v1/auth/instagram-contract-probe/identity/" + endpoint
            )
            assert result.status_code == 404
    assert not calls
    assert not store._entries  # pyright: ignore[reportPrivateUsage]
