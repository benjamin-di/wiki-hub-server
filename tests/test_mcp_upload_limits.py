import base64
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from test_gateway import KEY, headers
from test_http_mcp import FixtureVerifier

from wiki_hub.server import create_app


def upload_app(service, endpoint, limit):
    service.settings = replace(service.settings, upload_limit=limit, gateway_bearer_tokens=KEY)
    app = create_app(service.settings, service, FixtureVerifier())
    if endpoint == "gateway":
        return app, "/gateway/mcp", headers(), "ingest"
    return app, "/mcp", {"Authorization": "Bearer owner-token"}, "wiki_ingest"


@pytest.mark.parametrize("endpoint", ["oauth", "gateway"])
@pytest.mark.parametrize("oversized", [False, True], ids=["at-source-limit", "above-source-limit"])
async def test_mcp_upload_above_sdk_default_respects_source_limit(service, monkeypatch, endpoint, oversized):
    await service.create("owner", "starter", "Starter")
    monkeypatch.setattr(service, "process", AsyncMock())
    limit = 4 * 1024 * 1024
    source = b"x" * (limit + int(oversized))
    app, path, auth, name = upload_app(service, endpoint, limit)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=service.settings.public_url,
            headers={**auth, "Accept": "application/json, text/event-stream"}) as client:
        response = await client.post(path, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {
                "wiki": "starter", "filename": "synthetic-source.txt",
                "content_base64": base64.b64encode(source).decode(),
                "instructions": "\U0001f4c4" * 4000, "submission_id": "synthetic-large-upload",
            }},
        })
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        if oversized:
            assert result["isError"]
            assert "configured upload limit" in str(result)
            assert service.state.jobs("starter") == []
        else:
            assert not result.get("isError"), result
            job = result["structuredContent"]
            assert job["submission_id"] == "synthetic-large-upload"
            assert Path(service.state.job(job["id"])["source_path"]).read_bytes() == source
            assert len(service.state.jobs("starter")) == 1


@pytest.mark.parametrize("endpoint", ["oauth", "gateway"])
@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "streamed"])
async def test_mcp_rejects_request_beyond_configured_envelope(service, endpoint, chunked):
    app, path, auth, _ = upload_app(service, endpoint, 1024)
    data = b"x" * (256 * 1024)

    async def chunks():
        for start in range(0, len(data), 8192):
            yield data[start:start + 8192]

    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=service.settings.public_url,
            headers={**auth, "Accept": "application/json, text/event-stream"}) as client:
        response = await client.post(path, content=chunks() if chunked else data)
        assert response.status_code == 413, response.text
