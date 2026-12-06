"""Ownership is a content permission, distinct from operating the instance."""

import asyncio
import json
import subprocess
import sys

import pytest

from wiki_hub.forgejo import ForgejoError
from wiki_hub.service import Denied, Service
from wiki_hub.state import AccessConflict, State

OPERATION = "transfer-fixture-0001"


async def transfer(service, owner="person", **kwargs):
    return await service.transfer_ownership("owner", "starter", owner, operation_id=OPERATION,
                                            expected_owner="owner", expected_version=0, **kwargs)


async def test_creation_for_another_person_never_grants_operator_access(service, monkeypatch):
    calls = []
    monkeypatch.setattr(service.forgejo, "set_collaborator", lambda *args: calls.append(args))
    await service.create("owner", "starter", "Starter", owner="person")
    assert service.state.wiki("starter")["owner"] == "person"
    assert service.state.wiki("starter")["repo_owner"] == "storage"
    assert calls == [("storage", "starter", "person", "admin")]
    assert await service.list_wikis("owner") == []
    assert (await service.effective_access("owner"))["wikis"] == []
    assert (await service.effective_access("person"))["wikis"][0]["permissions"] == [
        "read", "contribute", "write", "admin"]
    with pytest.raises(Denied):
        await service.read_page("owner", "starter", "wiki/index.md")
    with pytest.raises(Denied):
        await service.clone("owner", "starter")


async def test_transfer_revokes_previous_owner_and_preserves_history(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    await service.create("owner", "unrelated", "Unrelated")
    before = await service.history("owner", "starter")
    calls = []
    monkeypatch.setattr(service.forgejo, "revoke_repository_credentials", lambda *args: calls.append(args))
    result = await transfer(service)
    assert result["status"] == "completed"
    assert {args[1] for args in calls} == {"starter"}
    assert len(calls) == 2
    assert await service.history("person", "starter") == before
    assert [row["slug"] for row in await service.list_wikis("owner")] == ["unrelated"]
    for operation in (service.pages("owner", "starter"), service.search("owner", "starter", "Starter"),
                      service.clone("owner", "starter"), service.access("owner", "starter")):
        with pytest.raises(Denied):
            await operation
    assert await transfer(service) == result  # Lost success reply is safe to replay after losing ownership.
    assert (await service.ownership_status("owner", "starter", OPERATION))["status"] == "completed"
    assert "snapshot" not in result


async def test_backend_failure_denies_everyone_and_retry_survives_restart(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    before = service.state.wiki("starter")
    original = service.forgejo.project_repository_access

    def fail(*args):
        raise ForgejoError("Synthetic permission failure after moving storage")

    monkeypatch.setattr(service.forgejo, "project_repository_access", fail)
    with pytest.raises(ForgejoError):
        await transfer(service)
    assert service.state.wiki("starter") == before
    assert State(service.settings.state_dir).ownership_pending("starter")
    for subject in ("owner", "person"):
        with pytest.raises(Denied):
            service.allowed(subject, "starter")
    restarted = Service(service.settings, service.forgejo)
    monkeypatch.setattr(service.forgejo, "project_repository_access", original)
    assert (await transfer(restarted))["status"] == "completed"
    assert restarted.allowed("person", "starter")["owner"] == "person"


async def test_retry_inputs_and_access_version_are_immutable(service):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "reader", "read")
    with pytest.raises(AccessConflict):
        await transfer(service)
    version = service.state.access_version("starter")
    await service.transfer_ownership("owner", "starter", "person", operation_id=OPERATION,
                                     expected_owner="owner", expected_version=version)
    with pytest.raises(AccessConflict):
        await transfer(service, "someone-else")
    with pytest.raises(Denied):
        await service.transfer_ownership("owner", "starter", "owner", operation_id="transfer-fixture-0002",
                                         expected_owner="person", expected_version=version + 2)


@pytest.mark.parametrize('completed', [False, True])
async def test_retained_retries_validate_authority_without_provisioning_storage(service, monkeypatch, completed):
    await service.create('owner', 'starter', 'Starter')
    project = service.forgejo.project_repository_access

    def failed(*args):
        raise ForgejoError('Synthetic interrupted transfer')

    if not completed:
        monkeypatch.setattr(service.forgejo, 'project_repository_access', failed)
        with pytest.raises(ForgejoError):
            await transfer(service)
        monkeypatch.setattr(service.forgejo, 'project_repository_access', project)
    else:
        await transfer(service)

    def unexpected(*args):
        pytest.fail('A retained retry must never provision storage')

    monkeypatch.setattr(service.forgejo, 'ensure_storage', unexpected)
    original = dict(subject='owner', slug='starter', owner='person', operation_id=OPERATION,
                    expected_owner='owner', expected_version=0)
    for changed in ({'subject': 'person'}, {'slug': 'unowned-one'}, {'owner': 'someone-else'},
                    {'expected_owner': 'person'}, {'expected_version': 1},
                    {'subject': 'person', 'slug': 'unowned-two'}):
        # Unknown names now fail at the alias boundary before retained-operation
        # lookup; both refusals must precede any external provisioning.
        with pytest.raises((AccessConflict, Denied)):
            await service.transfer_ownership(**(original | changed))
    assert (await service.transfer_ownership(**original))['status'] == 'completed'


@pytest.mark.parametrize('suspended', ['person', 'recipient'])
async def test_queued_transfer_retry_cannot_overtake_completed_suspension(service, monkeypatch, suspended):
    await service.create('owner', 'starter', 'Starter', owner='person')
    arguments = dict(subject='person', slug='starter', owner='recipient', operation_id=OPERATION,
                     expected_owner='person', expected_version=0)
    project = service.forgejo.project_repository_access

    def failed(*args):
        raise ForgejoError('Synthetic interrupted transfer')

    monkeypatch.setattr(service.forgejo, 'project_repository_access', failed)
    with pytest.raises(ForgejoError):
        await service.transfer_ownership(**arguments)
    monkeypatch.setattr(service.forgejo, 'project_repository_access', project)
    monkeypatch.setattr(service.forgejo, 'transfer_storage',
                        lambda *args: pytest.fail('Suspended retry mutated the backend'))
    async with service.copy_lock:
        suspension = asyncio.create_task(service.user_status('owner', suspended, True))
        await asyncio.sleep(0)
        retry = asyncio.create_task(service.transfer_ownership(**arguments))
        await asyncio.sleep(0)
    assert await suspension == {'subject': suspended, 'suspended': True, 'pending': False}
    with pytest.raises(Denied):
        await retry
    assert service.state.wiki('starter')['owner'] == 'person'
    assert service.state.ownership_pending('starter')


async def test_delegated_admin_cannot_transfer_and_agents_lose_their_owner_ceiling(service):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "manager", "admin")
    with pytest.raises(Denied):
        await service.transfer_ownership("manager", "starter", "manager", operation_id=OPERATION,
                                         expected_owner="owner", expected_version=2)
    agent = await service.add_agent("owner", "Reader")
    await service.share("owner", "starter", agent["id"], "read")
    version = service.state.access_version("starter")
    await service.transfer_ownership("owner", "starter", "person", operation_id=OPERATION,
                                     expected_owner="owner", expected_version=version)
    with pytest.raises(Denied):
        await service.pages(agent["id"], "starter")
    assert service.allowed("manager", "starter", "admin")


async def test_cancellation_drains_projection_and_leaves_recoverable_denial(service, monkeypatch):
    import threading

    await service.create("owner", "starter", "Starter")
    started, finish = threading.Event(), threading.Event()
    original = service.forgejo.transfer_storage

    def blocked(*args):
        started.set()
        assert finish.wait(10)
        original(*args)

    monkeypatch.setattr(service.forgejo, "transfer_storage", blocked)
    task = asyncio.create_task(transfer(service))
    await asyncio.to_thread(started.wait, 10)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service.state.ownership_pending("starter")
    assert (await transfer(service))["status"] == "completed"


async def test_owner_clone_always_uses_callers_identity(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    calls = []

    def credential(*args, **kwargs):
        calls.append(kwargs)
        return {"url": "synthetic", "username": "person", "token": "synthetic"}

    monkeypatch.setattr(service.forgejo, "clone_credential", credential)
    await service.clone("owner", "starter")
    assert calls == [{"subject": "owner"}]


async def test_pending_operation_snapshot_retains_the_original_repository_identity(service, monkeypatch):
    await service.create("owner", "starter", "Starter")

    def fail(*args):
        raise ForgejoError("Synthetic lost reply")

    monkeypatch.setattr(service.forgejo, "transfer_storage", fail)
    with pytest.raises(ForgejoError):
        await transfer(service)
    op = service.state.ownership_operation(OPERATION)
    assert json.loads(op["snapshot"])["wiki"]["repo_id"] == service.state.wiki("starter")["repo_id"]
    assert op["source_storage"] == "storage"


async def test_operator_can_retry_failed_provisioning_without_receiving_content_access(service, monkeypatch):
    seed = service.git.seed

    def failed(*args):
        raise RuntimeError('Synthetic failed seed')

    monkeypatch.setattr(service.git, 'seed', failed)
    with pytest.raises(RuntimeError, match='failed seed'):
        await service.create('owner', 'starter', 'Starter', owner='person')
    monkeypatch.setattr(service.git, 'seed', seed)
    assert (await service.create('owner', 'starter', 'Starter', owner='person'))['status'] == 'ready'
    with pytest.raises(Denied):
        await service.pages('owner', 'starter')


async def test_new_owner_previous_read_grant_cannot_weaken_copy_permissions(service, monkeypatch):
    await service.create('owner', 'starter', 'Starter')
    await service.share('owner', 'starter', 'person', 'read')
    await service.transfer_ownership('owner', 'starter', 'person', operation_id=OPERATION,
                                     expected_owner='owner', expected_version=service.state.access_version('starter'))
    assert service.state.grants('starter') == []
    calls = []
    monkeypatch.setattr(service.forgejo, 'set_collaborator', lambda *args: calls.append(args))
    await service.wiki_settings('person', 'starter', False)
    await service.wiki_settings('person', 'starter', True)
    assert calls[-1] == ('storage', 'starter', 'person', 'admin')


async def test_provisioning_projection_cannot_overtake_completed_copy_revocation(service, monkeypatch):
    import threading

    started, release = threading.Event(), threading.Event()
    roles = {}

    def blocked(owner, slug, subject, role):
        if not started.is_set():
            started.set()
            assert release.wait(10)
        roles[subject] = role

    monkeypatch.setattr(service.forgejo, 'set_collaborator', blocked)
    creation = asyncio.create_task(service.create('owner', 'starter', 'Starter', owner='person'))
    assert await asyncio.to_thread(started.wait, 10)
    revocation = asyncio.create_task(service.user_settings('owner', 'person', False))
    await asyncio.sleep(0)
    assert not revocation.done()
    release.set()
    await creation
    await revocation
    assert roles == {'person': 'none'}
    assert service.state.copy_setting('user', 'person') == {'local_copies': False, 'pending': False}


async def test_host_projection_serializes_revocation_and_waiter_cancellation(service, monkeypatch):
    await service.create('owner', 'starter', 'Starter', owner='person')
    roles = {'person': 'admin'}
    monkeypatch.setattr(service.forgejo, 'set_collaborator',
                        lambda storage, slug, subject, role: roles.update({subject: role}))
    code = ('import sys\nfrom pathlib import Path\nfrom wiki_hub.copy_lock import file_lock\n'
            'with file_lock(Path(sys.argv[1])):\n print("held", flush=True)\n sys.stdin.readline()\n')
    with subprocess.Popen([sys.executable, '-c', code, str(service.settings.state_dir / '.access-projection.lock')],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as host:
        try:
            assert await asyncio.to_thread(host.stdout.readline) == 'held\n'
            waiting = asyncio.create_task(service.user_settings('owner', 'person', False))
            await asyncio.sleep(0.1)
            assert not waiting.done()
            assert service.state.copy_setting('user', 'person') == {'local_copies': True, 'pending': False}
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            retry = asyncio.create_task(service.user_settings('owner', 'person', False))
            await asyncio.sleep(0.1)
            assert not retry.done()
            host.stdin.write('\n')
            host.stdin.flush()
            await retry
            assert roles == {'person': 'none'}
            assert service.state.copy_setting('user', 'person') == {'local_copies': False, 'pending': False}
        finally:
            host.terminate()
            host.wait(timeout=10)


@pytest.mark.parametrize('recipient', ['client-worker-123', 'agent:worker', 'storage:worker'])
async def test_reserved_workload_subjects_cannot_become_wiki_owners(service, recipient):
    from wiki_hub.gitstore import ContentError

    with pytest.raises(ContentError):
        await service.create('owner', 'starter', 'Starter', owner=recipient)
    await service.create('owner', 'starter', 'Starter')
    with pytest.raises(ContentError):
        await transfer(service, recipient)
    assert service.state.wiki('starter')['owner'] == 'owner'


@pytest.mark.parametrize('status', ['provisioning', 'activating'])
async def test_incomplete_import_policy_denies_reads_copies_and_operator_creation_recovery(service, status):
    from wiki_hub.gitstore import ContentError

    await service.create('owner', 'starter', 'Starter')
    with service.state.connect() as db:
        db.execute('UPDATE wikis SET status=? WHERE slug=?', (status, 'starter'))
    with pytest.raises(Denied):
        await service.read_page('owner', 'starter', 'wiki/index.md')
    with pytest.raises(Denied):
        await service.clone('owner', 'starter')
    with pytest.raises(ContentError):
        await service.create('owner', 'starter', 'Starter')


async def test_archived_transfer_preserves_intended_git_roles_for_reopening(service, monkeypatch):
    await service.create('owner', 'starter', 'Starter')
    await service.share('owner', 'starter', 'writer', 'write')
    await service.archive('owner', 'starter', True)
    roles = {}
    monkeypatch.setattr(service.forgejo, 'project_repository_access',
                        lambda storage, slug, projected: roles.update(projected))
    await service.transfer_ownership('owner', 'starter', 'person', operation_id=OPERATION,
                                     expected_owner='owner', expected_version=service.state.access_version('starter'))
    assert roles == {'person': 'admin', 'writer': 'write'}
    with pytest.raises(Denied, match='content is sealed'):
        await service.clone('person', 'starter')
    await service.archive('person', 'starter', False)
    assert (await service.clone('person', 'starter'))['write'] is True
    assert roles == {'person': 'admin', 'writer': 'write'}
