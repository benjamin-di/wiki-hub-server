"""Real API routes and service guards, using synthetic identities and disposable Git."""

import httpx
import pytest
from fastmcp.server.auth import AccessToken, TokenVerifier

from wiki_hub.server import create_app


class Humans(TokenVerifier):
    async def verify_token(self, token):
        if token in {"owner", "manager", "editor", "reader", "stranger"}:
            return AccessToken(token=token, client_id="fixture", scopes=["wiki:access"], claims={"sub": token})
        return None


@pytest.mark.parametrize("subject,status", [("owner", 200), ("manager", 200), ("editor", 403),
                                          ("reader", 403), ("stranger", 403)])
async def test_bearer_patch_renames_only_for_owner_or_manager(service, settings, subject, status):
    await service.create("owner", "starter", "Starter")
    for recipient, role in (("manager", "admin"), ("editor", "write"), ("reader", "read")):
        await service.share("owner", "starter", recipient, role)
    app = create_app(settings, service, Humans())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        response = await client.patch("/api/wikis/starter", headers={"Authorization": "Bearer " + subject},
                                      json={"title": "Handbook", "expected_title": "Starter", "update_index": False})
        assert response.status_code == status
        assert service.state.wiki("starter")["title"] == ("Handbook" if status == 200 else "Starter")
        if status == 200:
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json()["index_updated"] is False
            event = service.state.access_activity("starter")[0]
            assert event["actor"] == subject and event["old_title"] == "Starter"


async def test_bearer_patch_cas_errors_authentication_and_method_isolation(service, settings):
    await service.create("owner", "starter", "Starter")
    app = create_app(settings, service, Humans())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        path = "/api/wikis/starter"
        data = {"title": "Handbook", "expected_title": "Starter", "update_index": False}
        headers = {"Authorization": "Bearer owner"}
        assert (await client.patch(path, json=data)).status_code == 401
        assert (await client.patch(path, headers=headers, json={"title": "Handbook"})).status_code == 400
        assert (await client.patch(path, headers=headers, json={**data, "update_index": "false"})).status_code == 400
        assert (await client.patch(path, headers=headers, json=data)).status_code == 200
        assert (await client.patch(path, headers=headers, json=data)).status_code == 409
        # Adding PATCH must never route into pre-existing POST-only branches.
        for other in ("/api/agents", "/api/users/settings", "/api/wikis/starter/archive", "/api/me"):
            assert (await client.patch(other, headers=headers, json={"suspended": True})).status_code == 405
        assert service.state.wiki("starter")["status"] == "ready"
