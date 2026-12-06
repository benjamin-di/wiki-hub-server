"""Alias entry points keep canonical locks, consent, replay, paths and fresh grants."""

import asyncio
import base64

import pytest

from wiki_hub.aliases import UNAVAILABLE, preserve_purged_names
from wiki_hub.forgejo import ForgejoError
from wiki_hub.service import Denied
from wiki_hub.state import AccessConflict, State


async def prefer(service, name='notes', old='atlas', version=0, actor='owner'):
    return await service.short_name(actor, 'atlas', short_name=name, expected_short_name=old,
                                    expected_name_version=version)


def catalog(service, slug='atlas', owner='owner'):
    service.state.add_wiki(slug, 'Atlas', owner, 'storage', 1)
    service.state.ready(slug)


async def test_alias_reads_search_clone_and_labels_use_same_canonical_storage(service):
    await service.create('owner', 'atlas', 'Atlas')
    repo = service.git.repo('atlas')
    revision = (await service.pages('owner', 'atlas'))['revision']
    result = await prefer(service)
    assert result == {'slug': 'atlas', 'short_name': 'notes', 'name_version': 1}
    for name in ('atlas', 'notes'):
        assert (await service.pages('owner', name))['wiki'] == 'atlas'
        read = await service.read_page('owner', name, 'wiki/index.md', revision)
        assert read['wiki'] == 'atlas' and read['revision'] == revision
        search = await service.search('owner', name, 'Atlas')
        assert all(hit['wiki'] == 'atlas' for hit in search['results'])
        assert (await service.clone('owner', name))['wiki'] == 'atlas'
        assert (await service.copy_access('owner', name))['wiki'] == 'atlas'
        assert service.wiki_label('owner', name) == service.wiki_label('owner', 'atlas')
    assert list(service.locks) == ['atlas']
    assert list(service.write_locks) == ['atlas']
    assert list(service.access_locks) == ['atlas']
    assert service.git.repo('atlas') == repo
    assert not service.git.repo('notes').exists()
    assert (await service.pages('owner', 'atlas'))['revision'] == revision  # no content rename
    listing = await service.list_wikis('owner')
    assert len(listing) == 1 and listing[0]['slug'] == 'atlas' and listing[0]['short_name'] == 'notes'
    assert listing[0]['name_version'] == 1 and 'aliases' not in listing[0]
    assert [row['slug'] for row in (await service.effective_access('owner'))['wikis']] == ['atlas']


async def test_submission_replay_and_maintenance_are_canonical_across_history(service, monkeypatch):
    catalog(service)
    calls = []

    async def process(job):
        calls.append(job)  # no model or Git action

    monkeypatch.setattr(service, 'process', process)
    await prefer(service)
    await prefer(service, 'research', 'notes', 1)
    payload = base64.b64encode(b'Exact original consent').decode()
    results = await asyncio.gather(*(service.ingest('owner', name, 'source.txt', payload,
                                                   submission_id='retained-consent')
                                     for name in ('atlas', 'notes', 'research')))
    assert len({row['id'] for row in results}) == 1
    assert all(row['wiki'] == 'atlas' for row in results)
    assert len(calls) == 1
    for name in ('atlas', 'notes', 'research'):
        observed = await service.submission('owner', name, 'retained-consent')
        assert observed['id'] == results[0]['id'] and observed['wiki'] == 'atlas'
        assert (await service.jobs('owner', name))['wiki'] == 'atlas'
    first = await service.maintain('owner', 'notes', 'Keep source references', 'retained-maintenance')
    again = await service.maintain('owner', 'research', 'Keep source references', 'retained-maintenance')
    assert first['id'] == again['id'] and first['wiki'] == 'atlas'
    await asyncio.gather(*service.tasks)
    assert len(calls) == 2
    assert service.state.submission('owner', 'notes', 'retained-consent') is None
    with service.state.connect() as db:
        assert {row[0] for row in db.execute('SELECT DISTINCT wiki FROM jobs')} == {'atlas'}


async def test_creation_checks_all_reservations_before_backend_and_retains_failed_claim(service, monkeypatch):
    catalog(service)
    await prefer(service)
    touched = []

    def fail(slug):
        touched.append(slug)
        raise ForgejoError('synthetic backend interruption')

    monkeypatch.setattr(service.forgejo, 'ensure_storage', fail)
    for new in (True, False):
        with pytest.raises(AccessConflict) as error:
            await service.create('owner', 'notes', 'Different', new=new)
        assert str(error.value) == UNAVAILABLE
    assert touched == []
    with pytest.raises(ForgejoError):
        await service.create('owner', 'new-wiki', 'Retained', 'Exact purpose')
    assert touched == ['new-wiki']
    assert service.state.name_reserved('new-wiki')
    assert service.state.resolve_name('new-wiki') is None
    # A restart cannot discard the interrupted reservation or change its inputs.
    State(service.settings.state_dir)
    with pytest.raises(AccessConflict, match='unavailable'):
        await service.create('owner', 'new-wiki', 'Different', 'Exact purpose')
    assert touched == ['new-wiki']
    monkeypatch.setattr(service.forgejo, 'ensure_storage', lambda slug: 'storage')
    with pytest.raises(AccessConflict, match='unavailable'):
        await service.create('owner', 'new-wiki', 'Retained', 'Exact purpose')
    assert (await service.retire_creation('owner', 'new-wiki'))['cleanup_pending']
    await service.create('owner', 'fresh-wiki', 'Retained', 'Exact purpose')
    with pytest.raises(AccessConflict, match='unavailable'):
        await service.create('owner', 'fresh-wiki', 'Retained', new=True)
    assert (await service.create('owner', 'fresh-wiki', 'Ignored title'))['slug'] == 'fresh-wiki'


async def test_revocation_after_wait_uses_canonical_lock_and_does_not_return_content(service):
    catalog(service)
    await prefer(service)
    service.state.set_grant('atlas', 'reader', 'read')
    service.state.projected('atlas', 'reader')
    async with service.lock('atlas'):
        request = asyncio.create_task(service.pages('reader', 'notes'))
        await asyncio.sleep(0)
        assert not request.done()
        service.state.set_grant('atlas', 'reader', 'none')
        service.state.projected('atlas', 'reader')
    with pytest.raises(Denied, match='No access'):
        await request


async def test_short_name_rechecks_authority_after_wait_and_has_independent_version(service):
    catalog(service)
    service.state.set_grant('atlas', 'manager', 'admin')
    service.state.projected('atlas', 'manager')
    async with service.write_lock('atlas'):
        request = asyncio.create_task(prefer(service, actor='manager'))
        await asyncio.sleep(0)
        assert not request.done()
        service.state.set_grant('atlas', 'manager', 'read')
        service.state.projected('atlas', 'manager')
    with pytest.raises(Denied):
        await request
    assert not service.state.name_reserved('notes')
    access_version = service.state.access_version('atlas')
    await prefer(service)
    assert service.state.access_version('atlas') == access_version
    # Ordinary title rename remains independent and can use an alias.
    await service.rename('owner', 'notes', 'New title', 'Atlas', update_index=False)
    assert (await service.short_name('owner', 'notes'))['name_version'] == 1
    assert service.state.wiki('atlas')['title'] == 'New title'


async def test_agents_never_gain_alias_grants_or_mutation_and_owner_ceiling_is_current(service):
    catalog(service)
    await prefer(service)
    agent = await service.add_agent('owner', 'Synthetic helper')
    with pytest.raises(Denied):
        await service.short_name(agent['id'], 'notes')
    await service.share('owner', 'notes', agent['id'], 'contribute')
    assert (await service.short_name(agent['id'], 'notes'))['slug'] == 'atlas'
    with pytest.raises(Denied):
        await prefer(service, 'research', 'notes', 1, actor=agent['id'])
    assert not service.state.name_reserved('research')
    assert service.state.role(agent['id'], 'atlas') == 'contribute'
    assert service.state.role(agent['id'], 'notes') is None
    service.state.set_user_status('owner', True)
    service.state.user_projected('owner')
    with pytest.raises(Denied):
        await service.short_name(agent['id'], 'notes')
    service.state.set_user_status('owner', False)
    service.state.user_projected('owner')
    await service.revoke_agent('owner', agent['id'])
    with pytest.raises(Denied):
        await service.jobs(agent['id'], 'notes')


async def test_manager_can_change_name_while_owner_suspended(service):
    catalog(service)
    service.state.set_grant('atlas', 'manager', 'admin')
    service.state.projected('atlas', 'manager')
    service.state.set_user_status('owner', True)
    service.state.user_projected('owner')
    assert (await prefer(service, actor='manager'))['short_name'] == 'notes'


@pytest.mark.parametrize('status', ['archived', 'archiving', 'reopening', 'trash', 'trashing',
                                   'purging', 'provisioning', 'activating'])
async def test_names_cannot_bypass_lifecycle_or_disclose_pending_metadata(service, status):
    catalog(service)
    await prefer(service)
    with service.state.connect() as db:
        db.execute('UPDATE wikis SET status=?', (status,))
    for name in ('atlas', 'notes'):
        with pytest.raises(Denied):
            await service.pages('owner', name)
        with pytest.raises((Denied, AccessConflict)):
            await prefer(service, 'new-name', 'notes', 1)
        with pytest.raises(Denied, match='^No access to this wiki.$'):
            await service.short_name('stranger', name)
    assert not service.state.name_reserved('new-name')


async def test_purged_names_deny_generically_and_never_retarget_old_consent(service):
    catalog(service)
    await prefer(service)
    with service.state.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        preserve_purged_names(db, 'atlas', 'date')
        db.execute("DELETE FROM access_operations WHERE wiki='atlas'")
        db.execute("DELETE FROM wikis WHERE slug='atlas'")
    for name in ('atlas', 'notes', 'unknown'):
        with pytest.raises(Denied, match='^No access to this wiki.$'):
            await service.submission('owner', name, 'retained')
        if name != 'unknown':
            with pytest.raises(AccessConflict, match='^That short name is unavailable.$'):
                await service.create('owner', name, 'New title')
    catalog(service, 'different')
    assert (await service.short_name('owner', 'different'))['slug'] == 'different'


async def test_importing_alias_metadata_is_human_only_and_content_remains_sealed(service):
    catalog(service)
    await prefer(service)
    agent = await service.add_agent('owner', 'Synthetic helper')
    await service.share('owner', 'atlas', agent['id'], 'read')
    with service.state.connect() as db:
        db.execute("UPDATE wikis SET status='importing' WHERE slug='atlas'")
    assert (await service.short_name('owner', 'notes'))['slug'] == 'atlas'
    with pytest.raises(Denied):
        await service.pages('owner', 'notes')
    with pytest.raises(Denied):
        await service.short_name(agent['id'], 'notes')
    with pytest.raises(AccessConflict):
        await prefer(service, 'research', 'notes', 1)
    assert not service.state.name_reserved('research')
