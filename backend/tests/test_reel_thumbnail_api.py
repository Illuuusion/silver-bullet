"""Private image route delegates only the authenticated creator identity."""

from uuid import UUID, uuid4

from app.api.routes.workspace import get_reel_thumbnail
from app.main import app
from test_instagram_oauth_api import BrowserFixture
from test_instagram_oauth_api import browser as browser


def test_thumbnail_requires_session_and_never_exposes_storage_or_provider_urls(
    browser: BrowserFixture,
) -> None:
    client, _, actor, secret = browser
    content = uuid4()

    class Reader:
        async def execute(
            self, creator: UUID, requested: UUID, account: UUID | None
        ) -> tuple[bytes, str] | None:
            assert creator == actor.creator.id and account is None
            return (b"\xff\xd8\xffsynthetic", "image/jpeg") if requested == content else None

    app.dependency_overrides[get_reel_thumbnail] = Reader
    path = f"/api/v1/workspace/content/{content}/thumbnail"
    assert client.get(path).status_code == 401
    client.cookies.set("superapp_session_dev", secret)
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == b"\xff\xd8\xffsynthetic"
    assert client.get(f"/api/v1/workspace/content/{uuid4()}/thumbnail").status_code == 404
