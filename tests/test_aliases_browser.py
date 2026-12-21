"""Cookie-only short-name edits preserve CSRF and canonical page/submission identity."""

import pytest
from starlette.testclient import TestClient
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in


def test_browser_route_csrf_methods_cas_and_canonical_links(browser_app):
    app, identity = browser_app
    state = app.state.service.state
    state.add_wiki('atlas', 'Atlas', 'owner', 'storage', 1)
    state.ready('atlas')
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        path = '/ui/api/wikis/atlas/short-name'
        payload = {'short_name': 'notes', 'expected_short_name': 'atlas', 'expected_name_version': 0}
        assert client.get(path).json() == {'slug': 'atlas', 'short_name': 'atlas', 'name_version': 0}
        assert client.patch(path, json=payload).status_code == 403
        headers = csrf_headers(client, app)
        assert client.patch(path, headers={**headers, 'Origin': 'https://other.example.test'},
                            json=payload).status_code == 403
        assert client.post(path, headers=headers, json=payload).status_code == 405
        for operation in ('archive', 'access', 'settings', 'sources'):
            assert client.patch('/ui/api/wikis/atlas/' + operation, headers=headers, json=payload).status_code == 405
        assert client.patch(path, headers=headers, json=payload).json() == {
            'slug': 'atlas', 'short_name': 'notes', 'name_version': 1}
        assert client.patch(path, headers=headers, json=payload).status_code == 409
        # Cookies cannot authorize the bearer endpoint.
        assert client.get('/api/wikis/notes/short-name').status_code == 401
        page = client.get('/wikis/notes/settings')
        assert page.status_code == 200
        assert '<h2>Optional alias</h2>' in page.text
        assert 'Permanent wiki ID: <code>atlas</code>' in page.text
        assert 'permanently reserved' in page.text
        assert 'data-wiki="atlas" data-expected-name="notes" data-name-version="1"' in page.text
        assert 'href="/wikis/atlas"' in page.text
        assert 'data-endpoint="/ui/api/wikis/atlas/settings"' in page.text
        state.add_job('retained-job', 'atlas', 'owner', 'source.txt', '/synthetic/source', '',
                      submission_id='consent', fingerprint='same')
        response = client.get('/ui/api/wikis/notes/submission?id=consent')
        assert response.status_code == 200 and response.json()['job']['wiki'] == 'atlas'
        assert response.json()['job']['id'] == 'retained-job'
        # An already connected session loses alias access as soon as its account does.
        state.set_user_status('owner', True)
        state.user_projected('owner')
        assert client.get('/ui/api/wikis/notes/short-name').status_code == 403


# These tests render the actual packaged settings HTML/JS against synthetic
# responses; no external browser/account or server is used.
@pytest.mark.soak
@pytest.mark.surface("web:wiki_settings_short_name")
def test_preferred_name_editor_sends_version_and_requires_review_after_conflict(browser_app):
    import os
    from importlib.resources import files

    from playwright.sync_api import expect, sync_playwright

    if not os.environ.get('WIKI_TEST_BROWSER'):
        pytest.skip('Set WIKI_TEST_BROWSER=chromium to exercise the settings editor')
    app, identity = browser_app
    service, web = app.state.service, app.state.web
    service.state.add_wiki('atlas', 'Atlas', 'owner', 'storage', 1)
    service.state.ready('atlas')
    service.state.change_short_name('atlas', 'owner', 'notes', 'atlas', 0)
    wiki = web.summarize('owner', 'atlas')
    calls = []
    unexpected = []
    common = {'person': {'subject': 'owner', 'name': 'Alex'}, 'csrf': 'synthetic-csrf', 'instance_owner': True,
              'current': 'wikis', 'drive_enabled': False}

    def respond(route):
        path = route.request.url.removeprefix(identity.settings.public_url).split('?', 1)[0]
        if path.startswith('/ui/assets/'):
            asset = path.rsplit('/', 1)[-1]
            media = {'app.js': 'text/javascript', 'app.css': 'text/css', 'logo.svg': 'image/svg+xml'}[asset]
            route.fulfill(body=files('wiki_hub').joinpath('web/static', asset).read_bytes(), content_type=media)
        elif path == '/ui/api/wikis/atlas/short-name':
            calls.append((route.request.method, route.request.post_data_json, route.request.headers))
            route.fulfill(status=409, content_type='application/json', body='{"error":"The short name changed."}')
        elif path.startswith('/ui/api/'):
            route.fulfill(content_type='application/json', body='{}')
        elif route.request.method != 'GET':
            unexpected.append((route.request.method, path))
            route.fulfill(status=404, content_type='application/json', body='{"error":"Not found"}')
        else:
            rendered = web.render('settings', wiki=wiki, copies={'pending': False, 'local_copies': True},
                                  archive={'pending': False, 'status': 'ready'}, **common)
            route.fulfill(status=200, headers=dict(rendered.headers), body=rendered.body)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route(identity.settings.public_url + '/**', respond)
        page.goto(identity.settings.public_url + '/wikis/atlas/settings')
        expect(page.get_by_role('heading', name='Optional alias', exact=True)).to_be_visible()
        expect(page.get_by_text('Permanent wiki ID:', exact=False)).to_contain_text('atlas')
        expect(page.get_by_text('permanently reserved', exact=False)).to_be_visible()
        page.get_by_label('Alias', exact=True).fill('research')
        page.get_by_role('button', name='Save alias', exact=True).click()
        expect(page.get_by_role('link', name='Reload current alias')).to_be_visible()
        expect(page.get_by_role('button', name='Save alias', exact=True)).to_be_disabled()
        assert len(calls) == 1
        assert not unexpected
        expect(page.locator('#message')).to_have_text('')
        method, body, headers = calls[0]
        assert method == 'PATCH'
        assert body == {'short_name': 'research', 'expected_short_name': 'notes', 'expected_name_version': 1}
        assert headers['x-csrf-token'] == 'synthetic-csrf'
        assert not errors
        browser.close()
