"""Legacy readable archives must be sealed before the server accepts requests."""

import pytest
from test_http_mcp import FixtureVerifier

from wiki_hub.forgejo import ForgejoError
from wiki_hub.server import create_app


@pytest.mark.parametrize("failure", [False, True])
async def test_server_seals_existing_archives_before_starting(settings, service, monkeypatch, failure):
    await service.create("owner", "handbook", "Handbook")
    # Model the persisted status of a readable archive from an older version.
    service.state.archive_transition("handbook", "archiving")
    service.state.archive_projected("handbook", True)
    events = []

    def revoke(*_args):
        events.append("revoke")
        if failure:
            raise ForgejoError("Synthetic credential revocation unavailable")

    monkeypatch.setattr(service.forgejo, "revoke_copies", revoke)
    monkeypatch.setattr(service, "start", lambda: events.append("start"))
    app = create_app(settings, service, FixtureVerifier())
    if failure:
        with pytest.raises(ForgejoError, match="Synthetic credential revocation unavailable"):
            async with app.router.lifespan_context(app):
                pytest.fail("Server admitted requests before sealing legacy credentials")
        assert events == ["revoke"]
    else:
        async with app.router.lifespan_context(app):
            assert events == ["revoke", "start"]
    assert service.state.wiki("handbook")["status"] == "archived"
