"""Entire HTTP -> Facebook MockTransport -> vault workflow; no external I/O."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr

from app.api.instagram_service_operator import COOKIE, PREFIX, OperatorSettings, create_operator_app
from app.infrastructure.instagram_service_auth import (
    SCOPES,
    FacebookServiceAuth,
    ServiceAuthError,
    ServiceSettings,
)
from app.infrastructure.instagram_service_operator import InstagramServiceOperator
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
from test_instagram_fresh import Store, Vault, debug
from test_instagram_hashtag_trends import NOW

ORIGIN = "https://operator.test"
PASSWORD = "synthetic-operator-password-32-characters"


def allow_owner_test(config: ServiceSettings) -> None:
    config.policy_approved = False
    config.owner_test_enabled = True
    config.meta_app_role_confirmed = True
    config.meta_development_access_confirmed = True
    config.owner_test_terms_approved = True


class MemoryStore(Store):
    async def purge_fresh(self, now: datetime, namespace: str, *, revoke: bool = False) -> None:
        for key, (data, _expires) in list(self.cache_data.items()):
            if data.get("catalog_namespace") == namespace:
                self.cache_data.pop(key)


class MemoryOperator(InstagramServiceOperator):
    def __init__(self, auth: FacebookServiceAuth, store: MemoryStore) -> None:
        super().__init__(auth, cast(SqlHashtagStore, store))
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def locked(self) -> AsyncGenerator[None]:
        async with self.lock:
            yield


class Harness:
    def __init__(self, **updates: Any) -> None:
        self.now = NOW
        self.calls: list[httpx.Request] = []
        self.failure: str = ""
        self.config = OperatorSettings(
            enabled=True,
            app_id="10001",
            page_id="10002",
            ig_user_id="10003",
            policy_approved=True,
            owner_approved=True,
            app_secret=SecretStr("synthetic-app-secret"),
            redirect_uri=ORIGIN + PREFIX + "/callback",
            operator_password=SecretStr(PASSWORD),
            operator_expires_at=NOW + timedelta(hours=8),
            **updates,
        )
        self.store, self.vault = MemoryStore(), Vault()
        self.auth = FacebookServiceAuth(
            self.config, self.store, self.vault, transport=httpx.MockTransport(self.meta)
        )
        self.app = create_operator_app(
            self.config, MemoryOperator(self.auth, self.store), clock=lambda: self.now
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url=ORIGIN,
            auth=("operator", PASSWORD),
            headers={"Origin": ORIGIN},
        )

    def meta(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.failure == "timeout":
            raise httpx.ReadTimeout("secret-raw-error", request=request)
        if self.failure == "190":
            return httpx.Response(400, json={"error": {"code": 190, "message": "secret-raw-error"}})
        if request.url.path.endswith("debug_token"):
            updates: dict[str, Any] = {}
            if self.failure == "app":
                updates["app_id"] = "wrong"
            if self.failure == "permissions":
                updates["scopes"] = []
            if self.failure == "revoked":
                updates.update(is_valid=False, error={"code": 190, "error_subcode": 458})
            if self.failure == "expired":
                updates["expires_at"] = int(NOW.timestamp())
            if self.failure == "short":
                updates["expires_at"] = int((NOW + timedelta(hours=12)).timestamp())
            if self.failure == "subject" and len(self.calls) >= 5:
                updates["user_id"] = "654321"
            return httpx.Response(200, json={"data": debug(**updates)})
        if request.url.path.endswith(self.config.page_id):
            return httpx.Response(
                200,
                json={
                    "id": self.config.page_id,
                    "instagram_business_account": {
                        "id": "wrong" if self.failure == "relationship" else self.config.ig_user_id
                    },
                },
            )
        if self.failure == "malformed":
            return httpx.Response(200, json={"access_token": None})
        return httpx.Response(200, json={"access_token": "synthetic-service-secret"})

    async def start(self) -> str:
        assert (await self.client.get(PREFIX)).status_code == 200
        response = await self.post("start")
        assert response.status_code == 303
        return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]

    async def post(self, action: str) -> httpx.Response:
        return await self.client.post(
            PREFIX + "/" + action, data={"csrf": self.client.cookies.get(COOKIE, "")}
        )

    async def callback(self, state: str, **params: str) -> httpx.Response:
        return await self.client.get(
            PREFIX + "/callback", params={"state": state, **(params or {"code": "synthetic-code"})}
        )


@pytest_asyncio.fixture
async def h() -> AsyncIterator[Harness]:
    harness = Harness()
    async with harness.client:
        yield harness


@pytest.mark.asyncio
async def test_full_browser_workflow_allowlisted_status_and_user_isolation(h: Harness) -> None:
    state = await h.start()
    assert not h.calls
    response = await h.callback(state)
    assert (
        response.status_code == 303 and response.headers["location"] == PREFIX + "?result=connected"
    )
    assert len(h.calls) == 6 and "fb_exchange_token" in h.calls[3].url.params
    status = await h.client.get(PREFIX + "/status")
    assert status.json()["state"] == "active"
    assert set(status.json()["permissions"]) == SCOPES
    assert len(h.calls) == 6  # Status never calls Meta.
    html = (await h.client.get(PREFIX)).text
    assert "Подключено" in html and "Расписание" in html
    assert "Конфигурация OAuth готова" in html
    for value in (status.text, html, str(h.store.cache_data)):
        assert "synthetic-service-secret" not in value and "synthetic-app-secret" not in value
    assert "vault_reference" not in status.text and "subject" not in status.text
    assert not any("session" in cookie.name.lower() for cookie in h.client.cookies.jar)
    assert (
        await h.client.get("/auth/instagram/callback?code=synthetic-code&state=" + state)
    ).status_code == 404
    assert (
        await h.client.post(
            "/social-connections/instagram/complete",
            json={"code": "synthetic-code", "state": state},
        )
    ).status_code == 404
    assert (await h.callback(state)).headers["location"].endswith("invalid_state")
    assert len(h.calls) == 6
    assert (await h.post("check")).status_code == 303 and len(h.calls) == 8
    assert (await h.post("disconnect")).status_code == 303
    assert not h.vault.secrets
    assert (await h.client.get(PREFIX + "/status")).json()["state"] == "reconnect_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,result,calls",
    [
        ("app", "wrong_app_id", 2),
        ("permissions", "permissions_denied", 2),
        ("expired", "token_expired", 2),
        ("relationship", "resource_mismatch", 3),
        ("timeout", "transport_error", 1),
        ("190", "reconnect_required", 1),
        ("short", "long_lived_token_required", 6),
        ("subject", "resource_mismatch", 6),
        ("malformed", "invalid_response", 1),
    ],
)
async def test_exchange_errors_consume_state_without_secrets(
    h: Harness, failure: str, result: str, calls: int
) -> None:
    state = await h.start()
    h.failure = failure
    response = await h.callback(state)
    assert response.headers["location"].endswith(result)
    assert len(h.calls) == calls and not h.vault.secrets
    assert (await h.callback(state)).headers["location"].endswith("invalid_state")
    assert len(h.calls) == calls
    assert "secret-raw-error" not in (await h.client.get(response.headers["location"])).text


@pytest.mark.asyncio
async def test_csrf_start_and_callback_binding_denial_replay_and_expiry(h: Harness) -> None:
    await h.client.get(PREFIX)
    csrf = h.client.cookies[COOKIE]
    for headers, data in [
        ({"Origin": "https://evil.test"}, {"csrf": csrf}),
        ({}, {"csrf": "wrong"}),
        ({}, {"csrf": "тест"}),
    ]:
        assert (
            await h.client.post(PREFIX + "/start", headers=headers, data=data)
        ).status_code == 403
    state = await h.start()
    assert (await h.callback("x" * 43)).headers["location"].endswith("invalid_state")
    # A second authenticated operator browser cannot redeem the first browser's state.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app),
        base_url=ORIGIN,
        auth=("operator", PASSWORD),
        headers={"Origin": ORIGIN},
    ) as other:
        await other.get(PREFIX)
        response = await other.get(
            PREFIX + "/callback", params={"state": state, "code": "synthetic-code"}
        )
        assert response.headers["location"].endswith("invalid_state")
    assert (await h.callback(state)).headers["location"].endswith("invalid_state")
    state = await h.start()
    response = await h.callback(
        state,
        error="access_denied",
        error_reason="secret-error",
        error_description="secret-details",
    )
    assert response.headers["location"].endswith("consent_denied")
    assert (await h.callback(state)).headers["location"].endswith("invalid_state")
    state = await h.start()
    h.now += timedelta(minutes=10)
    assert (await h.callback(state)).headers["location"].endswith("invalid_state")
    assert not h.calls


@pytest.mark.asyncio
async def test_concurrent_callbacks_exactly_once(h: Harness) -> None:
    state = await h.start()
    results = await asyncio.gather(h.callback(state), h.callback(state))
    assert sorted(r.headers["location"].split("=")[-1] for r in results) == [
        "connected",
        "invalid_state",
    ]
    assert len(h.calls) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,result,deleted",
    [
        ("permissions", "reconnect_required", False),
        ("190", "reconnect_required", False),
        ("relationship", "reconnect_required", False),
        ("app", "reconnect_required", False),
        ("revoked", "access_revoked", True),
    ],
)
async def test_only_confirmed_revocation_erases_vault_and_scoped_catalog(
    h: Harness, failure: str, result: str, deleted: bool
) -> None:
    await h.callback(await h.start())
    await h.store.cache(
        "catalog", {"catalog_namespace": h.config.namespace}, NOW + timedelta(days=1)
    )
    await h.store.cache("unrelated", {"catalog_namespace": "unrelated"}, NOW + timedelta(days=1))
    h.failure = failure
    await h.post("check")
    assert (await h.client.get(PREFIX + "/status")).json()["state"] == result
    assert bool(h.vault.secrets) is not deleted
    assert (await h.store.cached("catalog", NOW) is None) is deleted
    assert await h.store.cached("unrelated", NOW)
    await h.post("check")
    assert (await h.client.get(PREFIX + "/status")).json()["state"] == result


@pytest.mark.asyncio
async def test_dynamic_expiry_stale_check_and_transient_failure(h: Harness) -> None:
    await h.callback(await h.start())
    h.failure = "timeout"
    await h.post("check")
    assert h.vault.secrets
    saved = await h.store.cached(h.auth.key, NOW)
    assert saved
    saved["expires_at"] = (NOW + timedelta(days=2)).isoformat()
    assert (await h.client.get(PREFIX + "/status")).json()["state"] == "expiring_soon"
    h.now += timedelta(hours=24)
    assert (await h.client.get(PREFIX + "/status")).status_code == 401  # Operator deadline.
    assert (await h.auth.status(h.now))["state"] == "reconnect_required"  # Health freshness.
    h.now = NOW
    saved["expires_at"] = NOW.isoformat()
    before = len(h.calls)
    await h.post("check")
    assert len(h.calls) == before and h.vault.secrets
    assert (await h.auth.status(h.now))["state"] == "token_expired"


@pytest.mark.asyncio
async def test_failed_check_remains_visible_after_clean_dashboard_reload(h: Harness) -> None:
    await h.callback(await h.start())
    h.failure = "timeout"
    response = await h.post("check")
    assert response.headers["location"].endswith("transport_error")
    status = (await h.client.get(PREFIX + "/status")).json()
    assert status["reason"] == "transport_error" and status["state"] == "active"
    html = (await h.client.get(PREFIX)).text
    assert "Meta временно недоступна" in html and "secret-raw-error" not in html
    assert h.vault.secrets


@pytest.mark.asyncio
async def test_operator_access_browser_deadline_and_security_headers(h: Harness) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url=ORIGIN) as user:
        user.cookies.set("sb_session", "ordinary-user-session")
        for path in (
            PREFIX,
            PREFIX + "/status",
            PREFIX + "/callback?state=" + "a" * 43 + "&code=fake",
        ):
            assert (await user.get(path)).status_code == 401
        assert (
            await user.post(PREFIX + "/start", headers={"Origin": ORIGIN}, data={"csrf": "user"})
        ).status_code == 401
    response = await h.client.get(PREFIX)
    for header in (
        "cache-control",
        "referrer-policy",
        "content-security-policy",
        "x-frame-options",
    ):
        assert header in response.headers
    assert (
        "HttpOnly" in response.headers["set-cookie"]
        and "Secure" in response.headers["set-cookie"]
        and "SameSite=lax" in response.headers["set-cookie"]
        and "Path=" + PREFIX in response.headers["set-cookie"]
    )
    assert (
        await h.client.get(
            PREFIX, headers={"Host": "evil.test", "X-Forwarded-Host": "operator.test"}
        )
    ).status_code == 403
    assert (await h.client.get("http://operator.test" + PREFIX)).status_code == 403
    h.now += timedelta(minutes=30)
    assert (await h.post("start")).status_code == 403
    assert (await h.client.get(PREFIX)).status_code == 200
    h.now = h.config.operator_expires_at
    assert (await h.client.get(PREFIX)).status_code == 401
    assert not h.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "state=x&code=x",
        "state=" + "a" * 43 + "&code=x&code=y",
        "state=" + "a" * 43 + "&code=x&next=https://evil.test",
        "state=" + "a" * 43 + "&code=" + "x" * 5000,
    ],
)
async def test_callback_bounded_and_does_not_reflect_input(h: Harness, query: str) -> None:
    await h.client.get(PREFIX)
    response = await h.client.get(PREFIX + "/callback?" + query)
    assert response.status_code == 400 and not h.calls
    assert "evil.test" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "details",
    [
        {},
        {"error_description": "raw-secret"},
        {"error_code": "200", "error_description": "raw-secret"},
    ],
)
async def test_meta_denial_variants_consume_state(h: Harness, details: dict[str, str]) -> None:
    state = await h.start()
    response = await h.callback(state, error="access_denied", **details)
    assert response.headers["location"].endswith("consent_denied")
    assert (await h.callback(state)).headers["location"].endswith("invalid_state")
    assert not h.calls


@pytest.mark.asyncio
async def test_rotated_operator_credentials_invalidate_pending_browser(h: Harness) -> None:
    state = await h.start()
    rotated_password = "different-synthetic-operator-password"
    rotated_config = h.config.model_copy(update={"operator_password": SecretStr(rotated_password)})
    rotated_app = create_operator_app(
        rotated_config, MemoryOperator(h.auth, h.store), clock=lambda: NOW
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rotated_app),
        base_url=ORIGIN,
        auth=("operator", rotated_password),
        cookies=h.client.cookies,
    ) as client:
        response = await client.get(
            PREFIX + "/callback", params={"state": state, "code": "synthetic-code"}
        )
        assert response.status_code == 403
    assert not h.calls


@pytest.mark.asyncio
async def test_callback_referrer_and_missing_origin_rejected(h: Harness) -> None:
    state = await h.start()
    response = await h.callback(state)
    assert response.headers["referrer-policy"] == "no-referrer"
    h.client.headers.pop("origin")
    assert (await h.post("start")).status_code == 403
    assert (
        await h.client.post(PREFIX + "/check", content=b"x" * 4097, headers={"Origin": ORIGIN})
    ).status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fetch_metadata", [True, False], ids=["chromium", "safari-no-fetch-metadata"]
)
async def test_cross_site_callback_redirect_keeps_browser_binding(
    h: Harness, fetch_metadata: bool
) -> None:
    allow_owner_test(h.config)
    state = await h.start()
    h.client.headers.pop("origin")  # Top-level GET return from Facebook has no Origin.
    headers = {"Referer": "https://www.facebook.com/"}
    if fetch_metadata:
        headers.update({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})
    response = await h.client.get(
        PREFIX + "/callback", params={"state": state, "code": "synthetic-code"}, headers=headers
    )
    assert response.status_code == 303 and len(h.calls) == 6
    assert response.headers["referrer-policy"] == "no-referrer"
    # Redirect chains retain their cross-site provenance, even on the local final GET.
    headers.pop("Referer")
    page = await h.client.get(response.headers["location"], headers=headers)
    assert page.status_code == 200 and "Подключено" in page.text
    assert page.headers["referrer-policy"] == "same-origin"
    assert "Не одобрен" in page.text and "Выключен" in page.text
    assert len(h.calls) == 6
    replay = await h.client.get(
        PREFIX + "/callback", params={"state": state, "code": "synthetic-code"}, headers=headers
    )
    assert replay.headers["location"].endswith("invalid_state") and len(h.calls) == 6


@pytest.mark.asyncio
async def test_cross_site_console_requires_existing_browser_and_never_grants_post(
    h: Harness,
) -> None:
    await h.client.get(PREFIX)
    before = dict(h.store.cache_data)
    for cookie in ("", COOKIE + "=" + "x" * 43):
        response = await h.client.get(
            PREFIX, headers={"Sec-Fetch-Site": "cross-site", "Cookie": cookie}
        )
        assert response.status_code == 403
    assert h.store.cache_data == before
    assert (
        await h.client.get(PREFIX + "/status", headers={"Sec-Fetch-Site": "cross-site"})
    ).status_code == 403
    csrf = h.client.cookies[COOKIE]
    for headers in (
        {"Origin": "null", "Referer": ORIGIN + PREFIX},
        {"Origin": "https://evil.test", "Referer": ORIGIN + PREFIX},
        {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
    ):
        assert (
            await h.client.post(PREFIX + "/start", data={"csrf": csrf}, headers=headers)
        ).status_code == 403
    h.client.headers.pop("origin")
    assert (
        await h.client.post(
            PREFIX + "/start", data={"csrf": csrf}, headers={"Referer": ORIGIN + PREFIX}
        )
    ).status_code == 403
    assert not h.calls
    assert not any(key.startswith("service-oauth:") for key in h.store.cache_data)


@pytest.mark.asyncio
async def test_bad_callback_cookie_is_rejected_before_state_consumption(h: Harness) -> None:
    allow_owner_test(h.config)
    state = await h.start()
    response = await h.client.get(
        PREFIX + "/callback",
        params={"state": state, "code": "synthetic-code"},
        headers={"Sec-Fetch-Site": "cross-site", "Cookie": COOKIE + "=" + "x" * 43},
    )
    assert response.status_code == 403 and not h.calls
    assert (await h.callback(state)).headers["location"].endswith("connected")
    assert len(h.calls) == 6


@pytest.mark.asyncio
async def test_operator_last_update_includes_non_study_topics(h: Harness) -> None:
    from app.trends.fresh import FreshFeed

    feed = FreshFeed(h.store, h.config.namespace)
    await h.store.cache(
        feed.key("work"),
        {"status": "empty", "items": [], "fetched_at": NOW.isoformat()},
        NOW + timedelta(days=1),
    )
    response = await h.client.get(PREFIX + "/status")
    assert response.json()["last_updated_at"] == NOW.isoformat()
    assert not h.calls


@pytest.mark.asyncio
async def test_prepared_console_keeps_unapproved_oauth_disabled(h: Harness) -> None:
    h.config.enabled = False
    h.config.owner_approved = False
    h.config.policy_approved = False
    h.config.app_secret = None
    assert (await h.client.get(PREFIX)).status_code == 200
    assert (await h.client.get(PREFIX + "/status")).json()["state"] == "not_connected"
    for action in ("start", "check"):
        response = await h.post(action)
        assert response.status_code == 303
        assert response.headers["location"] == PREFIX + "?result=disabled"
    assert not h.calls and not h.vault.secrets
    assert not any(key.startswith("service-oauth:") for key in h.store.cache_data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,flag,reason",
    [
        ("enabled", "SB_IG_SERVICE_ENABLED=false", "не включён в окружении receiver"),
        ("owner_approved", "SB_IG_SERVICE_OWNER_APPROVED=false", "Нет отдельного разрешения"),
        (
            "policy_approved",
            "SB_IG_SERVICE_OWNER_TEST_ENABLED=false",
            "Режим тестового подключения",
        ),
        ("app_secret", "SB_IG_SERVICE_APP_SECRET отсутствует", "не загружен в процесс receiver"),
    ],
)
async def test_button_reports_each_blocker_without_starting_oauth(
    h: Harness, field: str, flag: str, reason: str
) -> None:
    setattr(h.config, field, None if field == "app_secret" else False)
    initial = await h.client.get(PREFIX)
    assert flag in initial.text and reason in initial.text
    assert "OAuth пока заблокирован" in initial.text
    assert "Конфигурация OAuth готова" not in initial.text
    assert (
        '<button type="submit" class="primary" aria-describedby="oauth-readiness">' in initial.text
    )
    assert "<script" not in initial.text
    if field != "app_secret":
        assert "App Secret: загружен в receiver." in initial.text
    response = await h.post("start")
    assert response.status_code == 303
    assert response.headers["location"] == PREFIX + "?result=disabled"
    page = await h.client.get(response.headers["location"])
    assert 'role="alert"' in page.text and "Подключение не начато" in page.text
    assert flag in page.text and reason in page.text
    for other in ("ENABLED", "OWNER_APPROVED", "POLICY_APPROVED"):
        other_flag = "SB_IG_SERVICE_" + other + "=false"
        assert (other_flag in page.text) == (other_flag == flag)
    assert not h.calls and not h.vault.secrets
    assert not any(key.startswith("service-oauth:") for key in h.store.cache_data)


@pytest.mark.asyncio
async def test_owner_test_oauth_without_public_policy_never_collects(h: Harness) -> None:
    allow_owner_test(h.config)
    h.config.schedule_enabled = True  # This alone never authorizes automatic collection.
    assert h.config.oauth_allowed and not h.config.collection_allowed and not h.config.allowed
    assert (await h.callback(await h.start())).headers["location"].endswith("connected")
    assert len(h.calls) == 6 and h.vault.secrets
    assert {r.url.path.rsplit("/", 1)[-1] for r in h.calls} == {
        "access_token",
        "debug_token",
        h.config.page_id,
    }
    status = (await h.client.get(PREFIX + "/status")).json()
    assert status["state"] == "active" and status["test_oauth_allowed"] is True
    assert status["public_data_approved"] is False
    assert status["automatic_collection_enabled"] is False
    html = (await h.client.get(PREFIX)).text
    for text in (
        'data-access="connection">Подключено',
        'data-access="test-oauth">Разрешён',
        'data-access="public-data">Не одобрен',
        'data-access="automatic-collection">Выключен',
    ):
        assert text in html
    assert not any("fresh" in key or "ledger" in key for key in h.store.cache_data)
    for method in (h.client.get, h.client.post):
        assert (await method(PREFIX + "/refresh")).status_code == 404
    for path, params in (
        ("99/recent_media", {}),
        ("99/top_media", {}),
        ("ig_hashtag_search", {}),
        (h.config.page_id, {"fields": "posts"}),
    ):
        with pytest.raises(ServiceAuthError, match="public_content_disabled"):
            await h.auth.request(path, SecretStr("synthetic-token"), params)
    assert len(h.calls) == 6
    assert (await h.post("check")).status_code == 303
    assert len(h.calls) == 8  # Only token health and Page -> IG, never publications.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        "owner_test_enabled",
        "meta_app_role_confirmed",
        "meta_development_access_confirmed",
        "owner_test_terms_approved",
        "owner_approved",
        "enabled",
    ],
)
async def test_owner_test_requires_every_confirmation(h: Harness, field: str) -> None:
    allow_owner_test(h.config)
    setattr(h.config, field, False)
    await h.client.get(PREFIX)
    response = await h.post("start")
    assert response.headers["location"] == PREFIX + "?result=disabled"
    html = (await h.client.get(response.headers["location"])).text
    assert "SB_IG_SERVICE_" + field.upper() + "=false" in html
    assert not h.calls and not h.vault.secrets
    assert not any(key.startswith("service-oauth:") for key in h.store.cache_data)


@pytest.mark.asyncio
async def test_owner_test_requires_operator_browser_binding(h: Harness) -> None:
    allow_owner_test(h.config)
    with pytest.raises(ServiceAuthError, match="operator_browser_required"):
        await h.auth.start(NOW)
    state = await h.start()
    with pytest.raises(ServiceAuthError, match="operator_browser_required"):
        await h.auth.connect(state, SecretStr("synthetic-code"), NOW)
    assert not h.calls and not h.vault.secrets


def test_factory_allows_preparation_without_policy_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import logging

    from fastapi import FastAPI

    from app.config import Settings
    from app.operations.instagram_service_operator import create_app

    def keep_logging(_level: int) -> None:
        pass

    monkeypatch.setattr(logging, "disable", keep_logging)
    monkeypatch.setattr(Settings, "model_config", dict(Settings.model_config))
    monkeypatch.setenv("APP_DATABASE_URL", "postgresql+asyncpg://unused@127.0.0.1:1/unused")
    monkeypatch.setenv("SB_IG_SERVICE_ENABLED", "false")
    monkeypatch.setenv("SB_IG_SERVICE_POLICY_APPROVED", "false")
    monkeypatch.setenv("SB_IG_SERVICE_OWNER_APPROVED", "false")
    monkeypatch.delenv("SB_IG_SERVICE_APP_SECRET", raising=False)
    monkeypatch.setenv("SB_IG_SERVICE_VAULT_KEY", base64.urlsafe_b64encode(b"v" * 32).decode())
    monkeypatch.setenv("SB_IG_SERVICE_OPERATOR_PASSWORD", PASSWORD)
    monkeypatch.setenv("SB_IG_SERVICE_OPERATOR_EXPIRES_AT", (NOW + timedelta(days=1)).isoformat())
    assert isinstance(create_app(), FastAPI)
