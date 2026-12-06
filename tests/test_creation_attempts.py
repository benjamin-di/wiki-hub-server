"""Interrupted claims are inspectable without content or mutable-name recovery."""

import asyncio
import sqlite3
import threading
from pathlib import Path

import httpx
import pytest
from fastmcp.server.auth import AccessToken, TokenVerifier
from starlette.testclient import TestClient
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in

from wiki_hub import aliases, cli
from wiki_hub.forgejo import ForgejoError
from wiki_hub.service import Denied, Service
from wiki_hub.state import AccessConflict, State


async def test_lost_backend_reply_restart_retire_keeps_unknown_identity_and_no_replay(service, monkeypatch):
    calls = []
    original = service.forgejo.create_repository

    def lost_reply(owner, slug):
        calls.append((owner, slug))
        original(owner, slug)
        raise ForgejoError('synthetic lost reply')

    monkeypatch.setattr(service.forgejo, 'create_repository', lost_reply)
    with pytest.raises(ForgejoError):
        await service.create('owner', 'atlas', 'Private title', 'Private purpose', owner='person')
    assert Path(service.forgejo.repository_url('storage', 'atlas')).is_dir()

    def unexpected(*args):
        pytest.fail('Inspection, retirement and blocked creation must not touch backend or content')

    monkeypatch.setattr(service.forgejo, 'ensure_storage', unexpected)
    monkeypatch.setattr(service.forgejo, 'create_repository', unexpected)
    monkeypatch.setattr(service.git, 'seed', unexpected)
    assert service.state.wiki('atlas') is None
    service.state = State(service.settings.state_dir)
    row = await service.inspect_creation('person', 'atlas')
    assert row['repo_owner'] == 'storage' and row['repo_id'] is None
    assert row['backend_outcome'] == 'repository_pending' and row['cleanup_pending']
    assert await service.list_wikis('person') == [] and await service.list_trash('person') == []
    for title in ('Private title', 'Different'):
        with pytest.raises(AccessConflict):
            await service.create('owner', 'atlas', title, 'Private purpose', owner='person')
    retired = await service.retire_creation('person', 'atlas')
    assert retired['status'] == 'retired' and retired['cleanup_pending'] is True
    assert retired['title'] == retired['purpose'] == '' and retired['repo_id'] is None
    assert await service.retire_creation('owner', 'atlas') == retired
    service.state = State(service.settings.state_dir)
    assert await service.inspect_creation('person', 'atlas') == retired
    assert [r['wiki'] for r in await service.creation_attempts('owner')] == ['atlas']
    assert service.state.name_reserved('atlas') and service.state.resolve_name('atlas') is None
    with service.state.connect() as db:
        assert db.execute('SELECT actor FROM wiki_creation_claims').fetchone()[0] == ''
        assert db.execute('SELECT purged_at FROM wiki_identities').fetchone()[0] is None
    with pytest.raises(AccessConflict):
        await service.create('owner', 'atlas', 'Replacement')
    with pytest.raises(AccessConflict, match='cleanup'):
        with service.state.connect() as db:
            aliases.preserve_purged_names(db, 'atlas', 'now')
    assert calls == [('storage', 'atlas')]


async def test_storage_identity_precedes_account_mutation_and_id_precedes_auth_recheck(service, monkeypatch):
    def interrupted_storage(slug):
        row = service.state.creation_claims()[0]
        assert row['repo_owner'].startswith('wiki-store-') and row['repo_id'] is None
        assert row['backend_outcome'] == 'storage_pending'
        raise ForgejoError('lost account reply')

    monkeypatch.setattr(service.forgejo, 'ensure_storage', interrupted_storage)
    with pytest.raises(ForgejoError):
        await service.create('owner', 'first', 'Private')
    assert (await service.retire_creation('owner', 'first'))['repo_id'] is None
    monkeypatch.setattr(service.forgejo, 'ensure_storage', lambda slug: 'storage')

    def observed(owner, slug):
        row = next(r for r in service.state.creation_claims() if r['wiki'] == slug)
        assert row['repo_owner'] == owner and row['backend_outcome'] == 'repository_pending'
        service.state.set_user_status('person', True)
        return {'id': 73}

    monkeypatch.setattr(service.forgejo, 'create_repository', observed)
    with pytest.raises(Denied):
        await service.create('owner', 'second', 'Private', owner='person')
    with service.state.connect() as db:
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            db.execute("UPDATE wiki_creation_claims SET repo_id=999 WHERE wiki='second'")
    row = await service.retire_creation('owner', 'second')
    assert row['repo_id'] == 73 and row['backend_outcome'] == 'observed'
    with pytest.raises(AccessConflict):
        service.state.creation_backend('second', 'replacement', 'observed', 999)
    assert (await service.inspect_creation('owner', 'second'))['repo_id'] == 73


@pytest.mark.parametrize('actor', ['stranger', 'agent:synthetic', 'person'])
async def test_current_authority_generic_denials_without_metadata(service, actor):
    service.state.claim_creation('atlas', 'owner', 'person', 'Private', 'Secret')
    if actor == 'person':
        service.state.set_user_status(actor, True)
    for slug in ('atlas', 'unknown'):
        for operation in (service.inspect_creation, service.retire_creation):
            with pytest.raises(Denied, match='^No access to this creation attempt.$'):
                await operation(actor, slug)
    assert service.state.creation_claims()[0]['title'] == 'Private'
    if actor != 'stranger':
        with pytest.raises(Denied):
            await service.creation_attempts(actor)
    else:
        assert await service.creation_attempts(actor) == []


async def test_retirement_waits_for_inflight_creation_and_rechecks_auth(service, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def blocked(owner, slug):
        started.set()
        assert release.wait(10)
        raise ForgejoError('lost reply')

    monkeypatch.setattr(service.forgejo, 'create_repository', blocked)
    creation = asyncio.create_task(service.create('owner', 'atlas', 'Private', owner='person'))
    assert await asyncio.to_thread(started.wait, 10)
    other_service = Service(service.settings, service.forgejo)
    retirement = asyncio.create_task(other_service.retire_creation('person', 'atlas'))
    await asyncio.sleep(0.03)
    assert not retirement.done()
    service.state.set_user_status('person', True)
    release.set()
    with pytest.raises(ForgejoError):
        await creation
    with pytest.raises(Denied, match='^No access to this creation attempt.$'):
        await retirement
    assert service.state.creation_claims()[0]['retired_at'] is None
    assert (await service.retire_creation('owner', 'atlas'))['cleanup_pending']


def test_retired_claim_cannot_resurrect_or_be_retargeted_and_v1_migration_is_lossless(tmp_path):
    state = State(tmp_path)
    claim = state.claim_creation('atlas', 'owner', 'person', 'Private', 'Purpose')
    # Copied pre-upgrade catalog; original v1 claims had no backend evidence.
    with state.connect() as db:
        db.execute('DROP TRIGGER immutable_creation_cleanup')
        db.execute('DROP TRIGGER retain_creation_cleanup')
        for column in ('repo_owner', 'repo_id', 'backend_outcome', 'retired_at'):
            db.execute(f'ALTER TABLE wiki_creation_claims DROP COLUMN {column}')
        db.execute('PRAGMA user_version=1')
    state = State(tmp_path)
    row = state.creation_claims()[0]
    assert all(row[key] == claim[key] for key in ('wiki', 'owner', 'title', 'purpose', 'created'))
    assert row['repo_id'] is None and row['repo_owner'] is None and row['backend_outcome'] == 'unknown'
    state.retire_creation('atlas')
    with pytest.raises(AccessConflict):
        state.add_wiki('atlas', 'Private', 'person', 'storage', 7, claim=claim)
    with state.connect() as db:
        for statement in ("UPDATE wiki_creation_claims SET retired_at=NULL",
                          "UPDATE wiki_creation_claims SET title='x'",
                          "UPDATE wiki_names SET wiki='replacement'", "DELETE FROM wiki_names"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
    with sqlite3.connect(state.path) as old:
        old.create_function('wiki_name_schema', 0, lambda: 1)
        with pytest.raises(sqlite3.IntegrityError, match='writer'):
            old.execute("INSERT INTO wiki_name_reservations VALUES('old-writer')")
    State(tmp_path)


class Humans(TokenVerifier):
    async def verify_token(self, token):
        return AccessToken(token=token, client_id='fixture', scopes=['wiki:access'], claims={'sub': token})


async def test_bearer_narrow_methods_and_current_authority(service, settings):
    from wiki_hub.server import create_app

    service.state.claim_creation('atlas', 'owner', 'person', 'Private', 'Purpose')
    agent = await service.add_agent('owner', 'Synthetic helper')
    app = create_app(settings, service, Humans())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        client.headers['Authorization'] = 'Bearer person'
        root = '/api/creation-attempts'
        for path, allowed in ((root, 'GET'), (root + '/atlas', 'GET'), (root + '/atlas/retire', 'POST')):
            for method in {'GET', 'POST', 'PATCH', 'DELETE'} - {allowed}:
                response = await client.request(method, path, json={})
                assert response.status_code == 405 and response.headers['Allow'] == allowed
        assert (await client.get(root + '/atlas')).json()['title'] == 'Private'
        assert (await client.get(root)).headers['Cache-Control'] == 'no-store'
        for actor in ('stranger', agent['credential'], 'person'):
            if actor == 'person':
                service.state.set_user_status(actor, True)
            client.headers['Authorization'] = 'Bearer ' + actor
            for name in ('atlas', 'unknown'):
                for method, suffix in (('GET', ''), ('POST', '/retire')):
                    response = await client.request(method, root + '/' + name + suffix)
                    assert response.status_code == 403
                    assert response.json() == {'error': 'No access to this creation attempt.'}
        client.headers['Authorization'] = 'Bearer owner'
        result = (await client.post(root + '/atlas/retire', json={})).json()
        assert result['status'] == 'retired' and result['cleanup_pending']


def test_browser_discovery_csrf_narrow_methods_and_retirement(browser_app):
    app, identity = browser_app
    state = app.state.service.state
    state.claim_creation('atlas', 'owner', 'owner', '<Private>', 'Purpose')
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        assert 'href="/creation-attempts"' in client.get('/').text
        page = client.get('/creation-attempts')
        assert page.status_code == 200 and '&lt;Private&gt;' in page.text
        assert 'Unknown — never inferred' in page.text and 'Retire attempt' in page.text
        root = '/ui/api/creation-attempts/atlas'
        assert client.post(root + '/retire', json={}).status_code == 403
        headers = csrf_headers(client, app)
        assert client.post(root, json={}, headers=headers).status_code == 405
        assert client.get(root + '/retire').status_code == 405
        assert client.patch(root + '/retire', json={}, headers=headers).status_code == 405
        result = client.post(root + '/retire', json={}, headers=headers)
        assert result.status_code == 200 and result.json()['cleanup_pending']
        page = client.get('/creation-attempts')
        assert '&lt;Private&gt;' not in page.text and '<span class="pill">retired</span>' in page.text
        assert 'Retire attempt…' not in page.text and 'storage removal is unconfirmed' in page.text
        state.set_user_status('owner', True)
        assert client.get(root).json()['error'] == 'No access to this creation attempt.'


@pytest.mark.parametrize('command', ['list', 'inspect', 'retire'])
def test_cli_separate_inspection_and_explicit_retirement(monkeypatch, capsys, command):
    class Store:
        def agent(self):
            return None

        def server(self):
            return 'https://wiki.example.test'

    calls = []

    class Client:
        def request(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {'wiki': 'atlas', 'status': 'retired', 'cleanup_pending': True}

    monkeypatch.setattr(cli, 'CredentialStore', Store)
    monkeypatch.setattr(cli, 'APIClient', lambda *args: Client())
    assert cli.main(['creation-attempt', command] + ([] if command == 'list' else ['atlas'])) == 0
    path = '/api/creation-attempts' + ('' if command == 'list' else '/atlas')
    if command == 'retire':
        path += '/retire'
    assert calls == [(('POST' if command == 'retire' else 'GET', path), {'json': {}} if command == 'retire' else {})]
    if command == 'retire':
        assert 'cleanup remains pending' in capsys.readouterr().err


async def test_cancelled_create_retains_observed_id_before_unlocking(service, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def backend(owner, slug):
        started.set()
        assert release.wait(10)
        return {'id': 74}

    monkeypatch.setattr(service.forgejo, 'create_repository', backend)
    creation = asyncio.create_task(service.create('owner', 'atlas', 'Private'))
    assert await asyncio.to_thread(started.wait, 10)
    creation.cancel()
    retirement = asyncio.create_task(service.retire_creation('owner', 'atlas'))
    await asyncio.sleep(0.03)
    assert not retirement.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await creation
    retired = await retirement
    assert retired['repo_id'] == 74 and retired['cleanup_pending']
    assert service.state.wiki('atlas') is None
    with service.state.connect() as db:
        for statement in ("UPDATE wiki_creation_claims SET repo_id=999", "DELETE FROM wiki_creation_claims"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)


@pytest.mark.soak
@pytest.mark.surface("web:creation_attempts_retire")
def test_creation_retirement_dialog_cancel_focus_and_pending_cleanup(browser_app):
    import os
    from importlib.resources import files

    from playwright.sync_api import expect, sync_playwright

    if not os.environ.get('WIKI_TEST_BROWSER'):
        pytest.skip('Set WIKI_TEST_BROWSER=chromium to exercise the retirement dialog')
    app, identity = browser_app
    web = app.state.web
    claim = app.state.service.state.claim_creation('atlas', 'owner', 'owner', 'Private title', 'Private purpose')
    attempt = app.state.service._creation_view(claim)
    calls = []
    common = {'person': {'subject': 'owner', 'name': 'Alex'}, 'csrf': 'synthetic-csrf', 'instance_owner': True,
              'current': 'wikis', 'drive_enabled': False}

    def respond(route):
        path = route.request.url.removeprefix(identity.settings.public_url).split('?', 1)[0]
        if path.startswith('/ui/assets/'):
            asset = path.rsplit('/', 1)[-1]
            media = {'app.js': 'text/javascript', 'app.css': 'text/css', 'logo.svg': 'image/svg+xml'}[asset]
            route.fulfill(body=files('wiki_hub').joinpath('web/static', asset).read_bytes(), content_type=media)
        elif path == '/ui/api/creation-attempts/atlas/retire':
            calls.append((route.request.method, route.request.post_data_json, route.request.headers))
            attempt.update(status='retired', retired_at='2026-11-02T00:00:00+00:00', title='', purpose='')
            import json
            route.fulfill(content_type='application/json', body=json.dumps(attempt))
        elif path.startswith('/ui/api/'):
            route.fulfill(content_type='application/json', body='{}')
        else:
            rendered = web.render('creation_attempts', attempts=[attempt], **common)
            route.fulfill(status=200, headers=dict(rendered.headers), body=rendered.body)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route(identity.settings.public_url + '/**', respond)
        page.goto(identity.settings.public_url + '/creation-attempts')
        button = page.get_by_role('button', name='Retire attempt…')
        button.click()
        expect(page.get_by_role('button', name='Cancel', exact=True)).to_be_focused()
        expect(page.locator('#confirm-name-field')).to_be_hidden()
        page.keyboard.press('Escape')
        expect(button).to_be_focused()
        assert calls == []
        button.click()
        expect(page.get_by_role('dialog').filter(has=page.locator('#confirm-title'))).to_contain_text(
            'cleanup remains pending')
        page.get_by_role('button', name='Retire attempt', exact=True).click()
        expect(page.locator('.pill', has_text='retired')).to_be_visible()
        expect(page.get_by_text('Private title', exact=True)).to_have_count(0)
        expect(page.get_by_text('Backend storage removal is unconfirmed.', exact=False)).to_be_visible()
        assert len(calls) == 1 and calls[0][0:2] == ('POST', {})
        assert calls[0][2]['x-csrf-token'] == 'synthetic-csrf'
        assert not errors
        browser.close()


async def test_successful_inflight_create_cannot_be_retired_as_incomplete(service, monkeypatch):
    started, release = threading.Event(), threading.Event()
    original = service.forgejo.create_repository

    def backend(owner, slug):
        started.set()
        assert release.wait(10)
        return original(owner, slug)

    monkeypatch.setattr(service.forgejo, 'create_repository', backend)
    creation = asyncio.create_task(service.create('owner', 'atlas', 'Private'))
    assert await asyncio.to_thread(started.wait, 10)
    other_service = Service(service.settings, service.forgejo)
    retirement = asyncio.create_task(other_service.retire_creation('owner', 'atlas'))
    await asyncio.sleep(0.03)
    assert not retirement.done()
    release.set()
    assert (await creation)['status'] == 'ready'
    with pytest.raises(Denied, match='^No access to this creation attempt.$'):
        await retirement
    assert service.state.creation_claim('atlas') is None
    assert service.state.wiki('atlas')['title'] == 'Private'
