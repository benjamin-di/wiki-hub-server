"""Narrow bearer routes and connected MCP sessions with synthetic principals."""

import httpx
import pytest
from fastmcp import Client
from fastmcp.server.auth import AccessToken, TokenVerifier
from starlette.testclient import TestClient

from wiki_hub.cli import HTTPService
from wiki_hub.mcp import create_mcp
from wiki_hub.server import create_app


class Humans(TokenVerifier):
    async def verify_token(self, token):
        if token in {'owner', 'reader', 'stranger'}:
            return AccessToken(token=token, client_id='fixture', scopes=['wiki:access'], claims={'sub': token})
        return None


async def test_bearer_cas_routes_method_isolation_metadata_and_denials(service, settings):
    service.state.add_wiki('atlas', 'Private title', 'owner', 'storage', 1)
    service.state.ready('atlas')
    app = create_app(settings, service, Humans())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        endpoint = '/api/wikis/atlas/short-name'
        assert (await client.get(endpoint)).status_code == 401
        client.headers['Authorization'] = 'Bearer owner'
        current = await client.get(endpoint)
        assert current.json() == {'slug': 'atlas', 'short_name': 'atlas', 'name_version': 0}
        assert current.headers['Cache-Control'] == 'no-store'
        payload = {'short_name': 'notes', 'expected_short_name': 'atlas', 'expected_name_version': 0}
        assert (await client.post(endpoint, json=payload)).status_code == 405
        for unrelated in ('archive', 'share', 'ownership', 'ingest', 'clone'):
            assert (await client.patch('/api/wikis/atlas/' + unrelated, json=payload)).status_code == 405
        assert (await client.patch(endpoint, json=payload)).status_code == 200
        assert (await client.patch(endpoint, json=payload)).status_code == 409
        assert (await client.get('/api/wikis/notes/short-name')).json()['slug'] == 'atlas'
        assert (await client.post('/api/wikis', json={'slug': 'notes', 'title': 'Other'})).json() == {
            'error': 'That short name is unavailable.'}
        service.state.set_grant('atlas', 'reader', 'read')
        service.state.projected('atlas', 'reader')
        client.headers['Authorization'] = 'Bearer reader'
        assert (await client.get('/api/wikis/notes/short-name')).status_code == 200
        assert (await client.patch(endpoint, json=payload)).status_code == 403
        for name in ('atlas', 'notes', 'unknown'):
            response = await client.get(f'/api/wikis/{name}/short-name', headers={'Authorization': 'Bearer stranger'})
            assert response.status_code == 403 and response.json() == {'error': 'No access to this wiki.'}
        service.state.set_grant('atlas', 'reader', 'none')
        service.state.projected('atlas', 'reader')
        assert (await client.get('/api/wikis/notes/short-name')).status_code == 403


@pytest.mark.parametrize('field,value', [('short_name', None), ('short_name', 'Wrong'), ('short_name', '../bad'),
                                        ('short_name', 'café'), ('short_name', 'a/b'),
                                        ('expected_name_version', True), ('expected_name_version', -1)])
async def test_invalid_cas_payload_never_changes_or_reserves(service, settings, field, value):
    service.state.add_wiki('atlas', 'Atlas', 'owner', 'storage', 1)
    service.state.ready('atlas')
    app = create_app(settings, service, Humans())
    payload = {'short_name': 'notes', 'expected_short_name': 'atlas', 'expected_name_version': 0, field: value}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        response = await client.patch('/api/wikis/atlas/short-name', json=payload,
                                      headers={'Authorization': 'Bearer owner'})
        assert response.status_code == 400
    assert not service.state.name_reserved('notes')
    assert service.state.wiki('atlas')['name_version'] == 0


async def test_connected_direct_and_http_mcp_sessions_resolve_alias_and_recheck_revocation(service, settings):
    await service.create('owner', 'atlas', 'Atlas')
    await service.short_name('owner', 'atlas', short_name='notes', expected_short_name='atlas', expected_name_version=0)
    await service.share('owner', 'atlas', 'reader', 'read')
    app = create_app(settings, service, Humans())
    headers = {'Authorization': 'Bearer reader', 'Accept': 'application/json, text/event-stream'}
    with TestClient(app, base_url=settings.public_url, headers=headers) as http:
        # The actual stdio service adapter delegates to the same authenticated routes.
        class Bridge:
            def request(self, method, path, **kwargs):
                response = http.request(method, path, **kwargs)
                if response.status_code >= 400:
                    raise ValueError(response.json()['error'])
                return response.json()

        bridge = create_mcp(HTTPService(Bridge()), subject_provider=lambda: 'cli', errors=(ValueError,))
        direct = create_mcp(service, subject_provider=lambda: 'reader')
        async with Client(direct) as native, Client(bridge) as stdio:
            for mcp in (native, stdio):
                tools = {tool.name for tool in await mcp.list_tools()}
                assert not any('short_name' in name or 'short-name' in name for name in tools)
                for name in ('atlas', 'notes'):
                    result = await mcp.call_tool('wiki_read', {'wiki': name, 'path': 'wiki/index.md'})
                    assert result.data['wiki'] == 'atlas'
                listing = (await mcp.call_tool('wiki_list')).data
                assert listing[0]['short_name'] == 'notes' and listing[0]['slug'] == 'atlas'
            remote_call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "wiki_read", "arguments": {"wiki": "notes", "path": "wiki/index.md"}}}
            remote = http.post('/mcp', json=remote_call).json()['result']
            assert not remote.get('isError')
            assert remote['structuredContent']['wiki'] == 'atlas'
            service.state.set_grant('atlas', 'reader', 'none')
            service.state.projected('atlas', 'reader')
            assert http.post('/mcp', json=remote_call).json()['result']['isError']
            for mcp in (native, stdio):
                denied = await mcp.call_tool('wiki_read', {'wiki': 'notes', 'path': 'wiki/index.md'},
                                             raise_on_error=False)
                assert denied.is_error
