"""The existing private avatar route authenticates and returns only bounded image bytes."""

from uuid import UUID, uuid4

from app.api.routes.account_center import get_account_avatar
from app.main import app
from test_instagram_oauth_api import BrowserFixture
from test_instagram_oauth_api import browser as browser


def test_avatar_session_image_fallback_and_credential_leakage(browser: BrowserFixture) -> None:
    client, _, actor, secret = browser
    account = uuid4()

    class Reader:
        async def execute(self, principal: object, requested: UUID) -> tuple[bytes, str] | None:
            assert principal == actor
            return (b"\xff\xd8\xffprofile-photo", "image/jpeg") if requested == account else None

    app.dependency_overrides[get_account_avatar] = Reader
    path = f"/api/v1/workspace/accounts/{account}/avatar"
    assert client.get(path).status_code == 401
    client.cookies.set("superapp_session_dev", secret)
    response = client.get(path)
    assert response.status_code == 200
    assert response.content == b"\xff\xd8\xffprofile-photo"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-type"] == "image/jpeg"
    assert secret not in response.text and "access_token" not in response.text
    assert client.get(f"/api/v1/workspace/accounts/{uuid4()}/avatar").status_code == 404
