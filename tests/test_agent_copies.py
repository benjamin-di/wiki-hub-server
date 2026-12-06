"""Managed copies retain the agent's identity and its owner's current ceiling."""

import asyncio
import threading

import pytest

from wiki_hub.forgejo import ForgejoError
from wiki_hub.service import Denied


async def registered(service, owner="reader"):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", owner, "write")
    agent = await service.add_workload_agent("owner", "Source filer", "source-filer", owner=owner)
    await service.share("owner", "starter", agent["id"], "contribute")
    return agent["id"]


async def test_agent_copy_uses_separate_readonly_identity_and_current_grants(service, monkeypatch):
    identifier = await registered(service)
    issued, members = [], []

    def issue(owner, slug, write, subject):
        issued.append((slug, write, subject))
        return {"url": "https://git.example.test/storage/starter.git", "username": subject, "token": "synthetic"}

    monkeypatch.setattr(service.forgejo, "clone_credential", issue)
    monkeypatch.setattr(service.forgejo, "set_collaborator", lambda *args: members.append(args[-2:]))
    assert (await service.clone(identifier, "starter", write=False))["write"] is False
    assert issued == [("starter", False, identifier)]
    assert members == [(identifier, "read")]
    assert await service.copy_access(identifier, "starter") == {
        "wiki": "starter", "role": "read", "local_copies": True}
    assert (await service.effective_access(identifier))["wikis"][0]["local_copies"] is True
    with pytest.raises(Denied, match="read-only"):
        await service.clone(identifier, "starter", write=True)
    await service.create("owner", "unshared", "Unshared")
    with pytest.raises(Denied):
        await service.clone(identifier, "unshared", write=False)


@pytest.mark.parametrize("change", ["owner_grant", "owner_policy", "wiki_policy", "suspension", "unshare", "revoke"])
async def test_agent_copy_revocation_follows_every_parent_boundary(service, monkeypatch, change):
    identifier = await registered(service)
    await service.clone(identifier, "starter", write=False)
    revoked, members = [], []
    monkeypatch.setattr(service.forgejo, "revoke_copies", lambda *args: revoked.append(args))
    monkeypatch.setattr(service.forgejo, "set_collaborator", lambda *args: members.append(args[-2:]))
    if change == "owner_grant":
        await service.share("owner", "starter", "reader", "none")
    elif change == "owner_policy":
        await service.user_settings("owner", "reader", False)
    elif change == "wiki_policy":
        await service.wiki_settings("owner", "starter", False)
    elif change == "suspension":
        await service.user_status("owner", "reader", True)
    elif change == "unshare":
        await service.share("owner", "starter", identifier, "none")
    else:
        await service.revoke_agent("reader", identifier)
    assert any(args[-1] == identifier for args in revoked)
    assert (identifier, "none") in members
    with pytest.raises(Denied):
        await service.clone(identifier, "starter", write=False)


async def test_owner_downgrade_keeps_only_read_copy_authority_and_requires_fresh_token(service, monkeypatch):
    identifier = await registered(service)
    revoked = []
    monkeypatch.setattr(service.forgejo, "revoke_copies", lambda *args: revoked.append(args[-1]))
    await service.share("owner", "starter", "reader", "read")
    assert identifier in revoked
    assert (await service.clone(identifier, "starter", write=False))["write"] is False
    with pytest.raises(Denied):
        service.allowed(identifier, "starter", "contribute")


@pytest.mark.parametrize("change", ["owner_policy", "unshare", "revoke"])
async def test_failed_agent_credential_revocation_never_reports_success(service, monkeypatch, change):
    identifier = await registered(service)
    revoke = service.forgejo.revoke_copies

    def unavailable(owner, slug, subject):
        if subject == identifier:
            raise ForgejoError("Synthetic credential backend outage")
        return revoke(owner, slug, subject)

    monkeypatch.setattr(service.forgejo, "revoke_copies", unavailable)

    async def apply():
        if change == "owner_policy":
            return await service.user_settings("owner", "reader", False)
        if change == "unshare":
            return await service.share("owner", "starter", identifier, "none")
        return await service.revoke_agent("reader", identifier)

    with pytest.raises(ForgejoError):
        await apply()
    with pytest.raises(Denied):
        await service.clone(identifier, "starter", write=False)
    if change == "owner_policy":
        assert service.state.copy_setting("user", "reader")["pending"]
    elif change == "unshare":
        assert next(row for row in service.state.grants("starter") if row["subject"] == identifier)["pending"]
    else:
        assert service.state.agent(identifier)["revoked"]
        assert service.state.agent(identifier)["pending"]
    monkeypatch.setattr(service.forgejo, "revoke_copies", revoke)
    await apply()
    if change == "revoke":
        assert not service.state.agent(identifier)["pending"]


async def test_agent_revocation_skips_drive_projection(service, monkeypatch):
    identifier = await registered(service)
    drive_calls = []

    async def unexpected_drive(slug):
        drive_calls.append(slug)
        raise AssertionError(f"Agent revocation should not project Drive for {slug}")

    monkeypatch.setattr(service, "_project_drive", unexpected_drive)
    result = await service.revoke_agent("reader", identifier)
    assert result == {"id": identifier, "revoked": True, "pending": False}
    assert drive_calls == []
    assert service.state.agent(identifier)["revoked"]
    assert not service.state.agent(identifier)["pending"]


async def test_ownership_transfer_revokes_agent_tokens_without_restoring_previous_owners_agents(service, monkeypatch):
    identifier = await registered(service)
    subjects, roles = [], []
    monkeypatch.setattr(service.forgejo, "revoke_repository_credentials", lambda *args: subjects.extend(args[-1]))
    monkeypatch.setattr(service.forgejo, "project_repository_access", lambda *args: roles.append(args[-1]))
    await service.transfer_ownership("owner", "starter", "new-owner", operation_id="transfer_agent_copy",
                                     expected_owner="owner", expected_version=service.state.access_version("starter"))
    assert identifier in subjects
    assert all(identifier not in row for row in roles)
    # The reader's explicit grant survives the transfer, so the agent can request
    # new read credentials; no old token or removed collaborator is restored.
    assert (await service.clone(identifier, "starter", write=False))["write"] is False


async def test_archive_and_reopen_revoke_agent_credentials(service, monkeypatch):
    identifier = await registered(service)
    revoked = []
    monkeypatch.setattr(service.forgejo, "revoke_copies", lambda *args: revoked.append(args[-1]))
    await service.archive("owner", "starter", True)
    await service.archive("owner", "starter", False)
    assert revoked.count(identifier) == 2


async def test_agent_revoke_waits_for_credential_issuance_and_revokes_before_success(service, monkeypatch):
    identifier = await registered(service)
    entered, release = threading.Event(), threading.Event()
    revoked = []
    issue = service.forgejo.clone_credential

    def blocked(*args, **kwargs):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("Test did not release credential issuance")
        return issue(*args, **kwargs)

    monkeypatch.setattr(service.forgejo, "clone_credential", blocked)
    monkeypatch.setattr(service.forgejo, "revoke_copies", lambda *args: revoked.append(args[-1]))
    clone = asyncio.create_task(service.clone(identifier, "starter", write=False))
    revoke = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        revoke = asyncio.create_task(service.revoke_agent("reader", identifier))
        await asyncio.sleep(0)
        assert service.state.agent(identifier)["revoked"]
        assert not revoke.done()
    finally:
        release.set()
        # Issuance cannot return a credential after the durable revoke, even
        # while the backend revocation is waiting for its projection barrier.
        with pytest.raises(Denied):
            await clone
        if revoke:
            await revoke
    assert identifier in revoked
    with pytest.raises(Denied):
        await service.clone(identifier, "starter", write=False)
