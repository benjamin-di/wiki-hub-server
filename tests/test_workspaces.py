"""Synthetic hosted lifecycle and current-access behavior; no installed quota claim."""
import asyncio
import contextlib
import copy
import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import LocalForgejo
from fastmcp import Client
from fastmcp.server.auth import AccessToken, TokenVerifier
from test_drive import accepted, commit
from test_drive_drops import make_drop

from wiki_hub.auth import GatewayAccessToken, WorkloadAccessToken
from wiki_hub.drive import SESSION_UID_BASE, DriveUnavailable
from wiki_hub.gitstore import ContentError
from wiki_hub.mcp import create_mcp
from wiki_hub.server import create_app
from wiki_hub.service import Denied, Service
from wiki_hub.state import State
from wiki_hub.workspace_protocol import FIXTURES_SHA256, ControlError, check_result, read_document, valid
from wiki_hub.workspaces import REFUSED, parse_receipt

ISSUER = "https://id.example.test"
FIXTURES = json.loads((Path(__file__).parent / "fixtures/hosted-runtime-v5.json").read_bytes())


def example(kind):
    return copy.deepcopy(next(row["value"] for row in FIXTURES["valid"] if row["kind"] == kind))


def write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


class Agent:
    def __init__(self, control):
        self.control = control
        self.passwords = {}
        self.connected = set()
        self.running = False

    def apply(self):
        desired = self.control / "accounts.tsv"
        generation, wanted = -1, {}
        if desired.exists():
            for line in desired.read_text().splitlines():
                fields = line.split("\t")
                if fields[0] == "generation":
                    generation = int(fields[1])
                elif fields[0] in ("device", "session"):
                    wanted[fields[2]] = fields[4]
        for account in wanted:
            secret = self.control / "secrets" / account
            if secret.exists():
                self.passwords[account] = secret.read_text().strip()
                secret.unlink()
        for account in set(self.passwords) - set(wanted):
            del self.passwords[account]
        lines = [f"generation\t{generation}", "agent\tdrive-agent/3\t" + "a" * 64]
        for account in sorted(set(self.passwords) | self.connected):
            kind = "device" if account.startswith("wd") else "session"
            lines.append(f"{kind}\t{account}\t{int(account in self.passwords)}\t"
                         f"{int(wanted.get(account) == 'active')}\t{int(account in self.connected)}")
        temporary = self.control / ".observed"
        temporary.write_text("\n".join(lines) + "\n")
        temporary.replace(self.control / "observed.tsv")
        locks = self.control / ".open-files"
        locks.write_text('{"contract": "drive-agent/3", "files": []}')
        locks.replace(self.control / "open-files.json")

    async def run(self):
        while self.running:
            self.apply()
            await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def running(agent):
    agent.running = True
    task = asyncio.create_task(agent.run())
    try:
        yield
    finally:
        agent.running = False
        await task


class FixtureVerifier(TokenVerifier):
    def __init__(self):
        super().__init__(required_scopes=["wiki:access"])

    async def verify_token(self, token):
        subject = token.removesuffix("-token")
        if token.endswith("-token") and subject in ("owner", "reader", "stranger"):
            return AccessToken(token=token, client_id="test-cli", subject=subject,
                               scopes=["wiki:access"], claims={"sub": subject})
        return None


@pytest.fixture
def hosted_settings(settings, tmp_path):
    return replace(settings, upload_limit=1024 * 1024, drive_dir=tmp_path / "drive",
                   drive_control_dir=tmp_path / "control", drive_server="files.example.test",
                   drive_confirm_seconds=1, workspace_sessions_enabled=True,
                   workspace_runtime_dir=tmp_path / "runtime", workspace_receipts_dir=tmp_path / "guard",
                   workspace_admission_dir=tmp_path / "admission", workspace_readiness_dir=tmp_path / "readiness")


def synthetic_guard(service, monkeypatch):
    ws = service.workspaces
    # Simulate privileged producers explicitly; production requires root-owned files.
    monkeypatch.setattr("wiki_hub.workspace_authority.IDENTITY", SimpleNamespace(source_revision="2" * 40))
    ws.authority.read = lambda path, **kw: read_document(path, digest=kw.get("digest"))
    monkeypatch.setattr(ws, "_receipt", lambda number, epoch, now, sessions=frozenset():
                        parse_receipt(read_document(ws.receipts / f"wr{number}.e{epoch}.json"),
                                      f"wr{number}", epoch, sessions, now))
    permit = example("admission")
    permit.update(issued_at=ws.now(), expires_at=ws.now() + 3600, fixtures_sha256=FIXTURES_SHA256,
                  subjects=[{"issuer": ISSUER, "subject": subject} for subject in ("owner", "reader")],
                  wikis=["garden", "notes"])
    write(service.settings.workspace_admission_dir / "admission.json", permit)
    storage = example("storage_ready")
    storage["observed_at"] = ws.now()
    storage["slots"][0]["owner"] = {"issuer": ISSUER, "subject": "reader"}
    write(ws.receipts / "storage.json", storage)
    runtime = service.state.workspace_runtime(ISSUER, "reader", create=True)
    ws.views.person_root(runtime["number"]).mkdir(mode=0o700, parents=True)


@pytest.fixture
def hosted(hosted_settings, tmp_path, monkeypatch):
    service = Service(hosted_settings, LocalForgejo(tmp_path))
    synthetic_guard(service, monkeypatch)
    return service


@pytest.fixture
def agent(hosted_settings):
    return Agent(hosted_settings.drive_control_dir)


def person(service, subject="reader", **kw):
    return service.workspaces.owner(subject, **kw)


async def ready(service, agent):
    for slug in ("garden", "notes", "private"):
        await service.create("owner", slug, slug.title())
        await service.refresh_drive(slug)
    await service.share("owner", "garden", "reader", "write")
    await service.share("owner", "notes", "reader", "read")
    agent.apply()


def desired(service):
    return read_document(service.settings.workspace_runtime_dir / "desired/wr1.json")


def hosted_view(service):
    return service.workspaces.views.person_root(1)


def observe(service, *, absent=False, old=None, schema="fleet-runtime.receipt/2"):
    ws = service.workspaces
    runtime = service.state.workspace_runtime_number(1)
    receipt = example("receipt")
    receipt.update(schema=schema, runtime="wr1", epoch=old or runtime["epoch"],
                   inspected_at=ws.now(), applied_generation=runtime["generation"],
                   state="absent" if absent else "running", container_absent=absent,
                   mount_client_absent=absent, expiry_armed_until=None if absent else ws.now() + 300)
    write(ws.receipts / f"wr1.e{receipt['epoch']}.json", receipt)
    for session in service.state.workspace_sessions(runtime=1):
        control = example("readiness")
        control.update(session=session["id"], epoch=runtime["epoch"],
                       applied_generation=runtime["generation"], observed_at=ws.now())
        write(ws.readiness / "wr1" / (session["id"] + ".json"), control)


async def opened(service, agent, wiki="garden"):
    session = await service.workspaces.open(person(service), wiki)
    await service.workspaces.reconcile()
    agent.apply()
    observe(service)
    view = next(row for row in await service.workspaces.list(person(service)) if row["id"] == session["id"])
    assert view["status"] == "running", (view, service.state.workspace_reset(1))
    return view


class Broker:
    """Adapter fake; does not qualify producer durability."""
    def __init__(self):
        self.calls = []
        self.wait = None
        self.context_epoch = None

    async def call(self, request):
        assert valid("control_request", request)
        result = await self._result(request)
        response = {"schema": "wiki-hub.runtime-control-result/1", "result": result,
                    **{key: request[key] for key in ("operation", "request_id", "runtime", "session",
                                                    "epoch", "generation")}}
        return check_result(request, response, 200)

    async def _result(self, request):
        self.calls.append(request)
        if self.wait:
            await self.wait()
        operation = request["operation"]
        if operation in ("stop", "cancel"):
            return {"acknowledged": True}
        if operation in ("open", "status"):
            return {"conversation": request.get("conversation", "c" * 32), "active_turn": None,
                    "last_sequence": 0, "context_epoch": self.context_epoch or request["epoch"]}
        if operation == "events":
            return {"events": [], "next": request["after"], "has_more": False}
        accepted_at = int(time.time())
        acceptance = {"origin": {key: request[key] for key in ("runtime", "session", "epoch", "generation")},
                      "accepted_at": accepted_at, "deadline_at": accepted_at + 900}
        return {"conversation": request["conversation"], "turn": request["request_id"],
                "state": "accepted", "reason": "none", "acceptance": acceptance}


async def test_adapter_fixture_responses_obey_every_frozen_control_union():
    broker = Broker()
    operations = set()
    for row in FIXTURES["valid"]:
        if row["kind"] == "control_request":
            await broker.call(row["value"])
            operations.add(row["value"]["operation"])
    assert operations == {"open", "status", "submit", "events", "cancel", "stop"}


@pytest.fixture
def broker(hosted):
    value = Broker()
    hosted.workspaces.broker = value
    return value


async def test_sessions_are_owner_bound_and_refusals_are_uniform(hosted, agent):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    refusals = set()
    for attempt in (lambda: hosted.workspaces.open(person(hosted, "stranger"), "garden"),
                    lambda: hosted.workspaces.open(person(hosted, "stranger"), "missing"),
                    lambda: hosted.workspaces.open(person(hosted), "private"),
                    lambda: hosted.workspaces.stop(person(hosted, "stranger"), session["id"]),
                    lambda: hosted.workspaces.resume(person(hosted, "stranger"), session["id"]),
                    lambda: hosted.workspaces.stop(person(hosted), "0" * 16)):
        with pytest.raises(Denied) as error:
            await attempt()
        refusals.add(str(error.value))
    assert refusals == {REFUSED}
    assert await hosted.workspaces.list(person(hosted, "stranger")) == []


async def test_hosted_contributor_drops_as_the_session_client(hosted, agent, monkeypatch):
    await ready(hosted, agent)
    await hosted.share("owner", "garden", "reader", "contribute")
    session = await opened(hosted, agent)
    settings = replace(hosted.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(hosted, "settings", settings)
    monkeypatch.setattr(hosted.workspaces.views, "settings", settings)

    async def runner(work, _job, raw, _reference):
        (work / "wiki/session.md").write_text(f"# Session\n\n[Original](../{raw})\n")

    monkeypatch.setattr(hosted, "runner", runner)
    runtime = hosted.state.workspace_runtime_number(1)
    root = hosted_view(hosted) / "garden"
    assert root.joinpath("raw").stat().st_mode & 0o7777 == 0o3770
    assert root.joinpath("output").stat().st_mode & 0o7777 == 0o755
    drop = root / "raw/session.txt"
    make_drop(monkeypatch, drop, b"Synthetic hosted source.\n", uid=SESSION_UID_BASE + runtime["account"])
    agent.apply()
    assert not await hosted.workspaces.edit_cycle(force=True)
    await asyncio.gather(*hosted.tasks)
    agent.apply()
    await hosted.workspaces.edit_cycle()
    [row] = hosted.drive_drop_rows("reader", "wr1")
    assert row["state"] == "Done" and not drop.exists()
    job = hosted.state.job(row["job"])
    assert job["subject"] == "reader" and job["client_id"] == f"workspace:{session['id']}"
    assert "Done" in (root.parent / "Wiki status.html").read_text()
    await hosted.share("owner", "garden", "reader", "read")
    assert desired(hosted)["state"] == "stopped"
    assert not hosted.workspaces._publishing(session["id"], "contribute")


async def test_initial_reset_is_stopped_until_materialized_and_ready(hosted, agent):
    await ready(hosted, agent)
    first = await hosted.workspaces.open(person(hosted), "garden")
    assert first["status"] == "starting"
    assert desired(hosted)["state"] == "stopped" and desired(hosted)["workspaces"] == []
    assert not (hosted_view(hosted) / "garden").exists()
    await hosted.workspaces.reconcile()
    assert desired(hosted)["state"] == "running"
    assert hosted.state.workspace_reset(1)["phase"] == "active"
    assert hosted.state.workspace_scope(1, 1)["wikis"] == ["garden"]
    assert not list(hosted_view(hosted).glob(".retained/*/epoch-0-*"))
    assert (await hosted.workspaces.list(person(hosted)))[0]["status"] == "starting"
    agent.apply()
    observe(hosted)
    assert (await hosted.workspaces.list(person(hosted)))[0]["status"] == "running"
    assert not (hosted.settings.workspace_runtime_dir / "connection-proofs").exists()


async def test_same_epoch_additions_commit_full_scope_before_materialization(hosted, agent, monkeypatch):
    await ready(hosted, agent)
    first = await opened(hosted, agent)
    plan = desired(hosted)
    materialize = hosted.workspaces.views.materialize

    def inspect(number, wiki, mode, **kw):
        scope = hosted.state.workspace_scope(number, 1)
        assert wiki["slug"] in scope["wikis"]
        with hosted.state.connect() as db:
            row = db.execute("SELECT phase FROM workspace_exposures WHERE runtime=1 AND epoch=1 AND wiki=?",
                             (wiki["slug"],)).fetchone()
        assert row["phase"] == "pending"
        return materialize(number, wiki, mode, **kw)

    monkeypatch.setattr(hosted.workspaces.views, "materialize", inspect)
    second = await opened(hosted, agent, "notes")
    assert second["id"] != first["id"]
    assert desired(hosted)["epoch"] == plan["epoch"] == 1
    assert desired(hosted)["account"] == plan["account"]
    assert hosted.state.workspace_scope(1, 1)["wikis"] == ["garden", "notes"]


@pytest.mark.parametrize("loss", ["read", "copy", "suspended"])
async def test_existing_list_disclosure_and_cleanup_after_access_loss(hosted, agent, broker, loss):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    (hosted_view(hosted) / "garden/wiki/draft.md").write_text("Protected draft")
    if loss == "read":
        hosted.state.set_grant("garden", "reader", "none")
    elif loss == "copy":
        hosted.state.set_copy_setting("user", "reader", False)
    else:
        hosted.state.set_user_status("reader", suspended=True)
    [view] = await hosted.workspaces.list(person(hosted, cleanup=True))
    assert view["wiki"] is None and view["mode"] is None and view["unpublished_pages"] == 0
    (hosted.settings.workspace_admission_dir / "admission.json").unlink()
    assert await hosted.workspaces.stop(person(hosted, cleanup=True), session["id"]) == {"acknowledged": True}
    assert desired(hosted)["state"] == "stopped"
    assert broker.calls[-1]["operation"] == "stop"


async def test_list_rechecks_after_scan_and_after_all_sessions(hosted, agent, monkeypatch):
    await ready(hosted, agent)
    await opened(hosted, agent)
    await hosted.share("owner", "notes", "reader", "write")
    await opened(hosted, agent, "notes")
    scan = hosted.workspaces.views.scan

    def revoke(number, slug, state):
        result = scan(number, slug, state)
        hosted.state.set_grant("garden", "reader", "none")
        return result

    monkeypatch.setattr(hosted.workspaces.views, "scan", revoke)
    rows = await hosted.workspaces.list(person(hosted))
    assert len(rows) == 2
    assert all(row["wiki"] is None and row["unpublished_pages"] == 0 for row in rows)


@pytest.mark.parametrize("operation", ["open", "status", "submit", "events"])
async def test_conversation_rechecks_full_scope_after_broker_wait(hosted, agent, broker, operation):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    await opened(hosted, agent, "notes")
    ws = hosted.workspaces
    ws.state.bind_workspace_conversation("c" * 32, 1, session["id"], 1)

    async def revoke():
        hosted.state.set_grant("notes", "reader", "none")

    broker.wait = revoke
    data = {"new_conversation": False} if operation == "open" else {"conversation": "c" * 32}
    if operation == "submit":
        data["prompt"] = "Synthetic prompt"
    if operation == "events":
        data["after"] = 0
    with pytest.raises(Denied, match=REFUSED):
        await ws.conversation(person(hosted), session["id"], operation, "a" * 32, **data)
    assert desired(hosted)["state"] == "stopped" and desired(hosted)["workspaces"] == []


async def test_old_context_conflicts_before_duplicate_dispatch(hosted, agent, broker):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    hosted.state.bind_workspace_conversation("c" * 32, 1, session["id"], 1)
    await hosted.workspaces.stop(person(hosted), session["id"])
    await hosted.workspaces.resume(person(hosted), session["id"])
    agent.apply()
    observe(hosted, absent=True, old=1)
    await hosted.workspaces.reconcile()
    agent.apply()
    observe(hosted)
    with pytest.raises(ControlError) as error:
        await hosted.workspaces.conversation(person(hosted), session["id"], "submit", "a" * 32,
                                            conversation="c" * 32, prompt="Same prompt")
    assert error.value.code == "conflict"
    assert all(call["operation"] == "stop" for call in broker.calls)


@pytest.mark.parametrize("family", ["materialize", "save_view_state", "archive_epoch", "recover_hosted", "retain"])
async def test_every_hosted_write_family_refuses_stale_storage(hosted, agent, family):
    await ready(hosted, agent)
    await opened(hosted, agent)
    storage = read_document(hosted.workspaces.receipts / "storage.json")
    storage["observed_at"] -= 61
    write(hosted.workspaces.receipts / "storage.json", storage)
    views = hosted.workspaces.views
    calls = {"materialize": lambda: views.materialize(1, hosted.state.wiki("garden"), "write"),
             "save_view_state": lambda: views.save_view_state(1, "garden", {}),
             "archive_epoch": lambda: views.archive_epoch(1, "garden", 1, 2, None),
             "recover_hosted": lambda: views.recover_hosted(1),
             "retain": lambda: views.retain(1, "garden", "Synthetic retention")}
    with pytest.raises(DriveUnavailable):
        calls[family]()


async def test_unqualified_slot_is_never_created_by_open(hosted, agent):
    await ready(hosted, agent)
    hosted_view(hosted).rmdir()
    with pytest.raises(DriveUnavailable):
        await hosted.workspaces.open(person(hosted), "garden")
    assert not hosted_view(hosted).exists()
    assert not hosted.state.workspace_sessions()


async def test_epoch_loss_preserves_mixed_buffers_and_builds_clean_current_source(hosted, agent, broker):
    await ready(hosted, agent)
    garden = await opened(hosted, agent)
    await hosted.share("owner", "notes", "reader", "write")
    notes = await opened(hosted, agent, "notes")
    page = hosted_view(hosted) / "notes/wiki/mixed.md"
    page.write_text("Derived from both garden and notes")
    inode = page.stat().st_ino
    await hosted.share("owner", "garden", "reader", "none")
    assert desired(hosted)["state"] == "stopped"
    assert page.exists()  # Old writer may still hold this inode until fresh fences.
    assert await hosted.workspaces.edit_cycle(force=True) == []
    agent.apply()
    observe(hosted, absent=True, old=1)
    await hosted.workspaces.reconcile()
    assert desired(hosted)["state"] == "running" and desired(hosted)["epoch"] == 2
    assert not page.exists()
    retained = hosted_view(hosted) / ".retained/notes/epoch-1-to-2/projection/wiki/mixed.md"
    assert retained.read_text() == "Derived from both garden and notes"
    assert retained.stat().st_ino == inode
    assert hosted.state.workspace_scope(1, 1)["complete"]
    assert hosted.state.workspace_scope(1, 1)["wikis"] == ["garden", "notes"]
    assert hosted.state.workspace_scope(1, 2)["wikis"] == ["notes"]
    with pytest.raises(Denied):
        hosted.workspaces.scope(person(hosted), 1, 1, historical=True)
    agent.apply()
    observe(hosted)
    assert (await hosted.workspaces.list(person(hosted)))[0]["id"] in (garden["id"], notes["id"])


@pytest.mark.parametrize("bad", ["old_schema", "stale", "held_client", "engine_present"])
async def test_fresh_independent_closure_is_required(hosted, agent, broker, bad):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    await hosted.workspaces.stop(person(hosted), session["id"])
    agent.apply()
    observe(hosted, absent=True, old=1)
    path = hosted.workspaces.receipts / "wr1.e1.json"
    value = read_document(path)
    if bad == "old_schema":
        value["schema"] = "fleet-runtime.receipt/1"
        value["attach"] = {}
    elif bad == "stale":
        value["inspected_at"] -= 61
    elif bad == "engine_present":
        value.update(state="running", container_absent=False, mount_client_absent=False,
                     expiry_armed_until=hosted.workspaces.now() + 300)
    else:
        agent.connected.add("ws1")
        agent.apply()
    write(path, value)
    await hosted.workspaces.reconcile()
    assert hosted.state.workspace_reset(1)["phase"] == "fence_pending"
    assert (hosted_view(hosted) / "garden").exists()
    assert not hosted.state.workspace_accounts(1)[0]["closed"]


async def test_account_retirement_publication_recovered_after_crash(hosted, agent, broker, monkeypatch):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    publish = hosted.workspaces._publish_accounts

    async def failed():
        raise OSError("Synthetic crash after database transition")

    monkeypatch.setattr(hosted.workspaces, "_publish_accounts", failed)
    with pytest.raises(OSError):
        await hosted.workspaces.stop(person(hosted), session["id"])
    assert hosted.state.workspace_accounts(1)[0]["retired_generation"] is None
    monkeypatch.setattr(hosted.workspaces, "_publish_accounts", publish)
    await hosted.workspaces.reconcile()
    assert hosted.state.workspace_accounts(1)[0]["retired_generation"] is not None
    assert desired(hosted)["state"] == "stopped"
    agent.apply()
    observe(hosted, absent=True, old=1)
    await hosted.workspaces.reconcile()
    assert hosted.state.workspace_accounts(1)[0]["closed"]


async def test_disabled_servers_offer_no_sessions(service):
    with pytest.raises(ContentError):
        await service.workspaces.open(person(service, "owner"), "garden")


def test_copied_state_additive_tables_preserve_existing_bindings(settings, tmp_path):
    import shutil
    state = State(settings.state_dir)
    runtime = state.workspace_runtime(ISSUER, "reader", create=True)
    state.add_workspace_session("a" * 16, ISSUER, "reader", "garden", runtime["number"])
    copied = tmp_path / "copy"
    with state.connect() as source:
        for table in ("workspace_epoch_scopes", "workspace_exposures", "workspace_resets",
                      "workspace_control_turns", "workspace_control_conversations"):
            source.execute(f"DROP TABLE {table}")
        source.commit()
        import sqlite3
        copied.mkdir()
        destination = sqlite3.connect(copied / "catalog.sqlite3")
        source.backup(destination)
        destination.close()
    # Use the actual catalog name rather than a live connection or file copy of WAL.
    if state.path.name != "catalog.sqlite3":
        shutil.move(copied / "catalog.sqlite3", copied / state.path.name)
    migrated = State(copied)
    assert migrated.workspace_session("a" * 16)["subject"] == "reader"
    assert migrated.workspace_runtime(ISSUER, "reader")["number"] == runtime["number"]
    assert migrated.workspace_scope(1, 1) is None


async def test_hosted_and_laptop_edits_merge_or_keep_conflict_copies_with_attribution(hosted, agent):
    await ready(hosted, agent)
    commit(hosted, "garden", "wiki/notes.md", "one\ntwo\nthree\nfour\nfive\n")
    await hosted.refresh_drive("garden")
    async with running(agent):
        await hosted.add_drive_device("reader", "Laptop")
    session = await opened(hosted, agent)
    number = next(row["number"] for row in hosted.state.drive_people() if row["subject"] == "reader")
    laptop = hosted.settings.drive_dir / "views" / f"wp{number}" / "garden" / "wiki" / "notes.md"
    remote = hosted_view(hosted) / "garden" / "wiki" / "notes.md"
    remote.write_text("ONE\ntwo\nthree\nfour\nfive\n")
    laptop.write_text("one\ntwo\nthree\nfour\nFIVE\n")
    [published] = await hosted.workspaces.edit_cycle(force=True)
    assert published["revision"] and published["conflicts"] == []
    repo = hosted.git.sync(hosted.state.wiki("garden"))
    message = hosted.git.run(repo, "log", "-1", "--format=%B").decode()
    assert message.splitlines()[0] == "Edit wiki pages from a hosted workspace"
    assert "Principal: reader\n" in message and f"Client: workspace:{session['id']}\n" in message
    job = hosted.state.job(published["job"])
    assert job["kind"] == "workspace-edit" and job["client_id"] == f"workspace:{session['id']}"
    [merged] = await hosted.drive_edit_cycle(force=True)
    assert merged["revision"] and merged["conflicts"] == []
    assert await accepted(hosted, "garden", "wiki/notes.md") == "ONE\ntwo\nthree\nfour\nFIVE\n"
    message = hosted.git.run(repo, "log", "-1", "--format=%B").decode()
    assert message.splitlines()[0] == "Edit wiki pages from the network drive" and "Client:" not in message
    await hosted.refresh_drive("garden")
    await hosted.workspaces.reconcile()
    assert remote.read_text() == laptop.read_text() == "ONE\ntwo\nthree\nfour\nFIVE\n"
    remote.write_text("ONE\ntwo\nthree, hosted\nfour\nFIVE\n")
    laptop.write_text("ONE\ntwo\nthree, laptop\nfour\nFIVE\n")
    [first] = await hosted.workspaces.edit_cycle(force=True)
    [second] = await hosted.drive_edit_cycle(force=True)
    assert first["revision"] and second["revision"] is None and len(second["conflicts"]) == 1
    assert await accepted(hosted, "garden", "wiki/notes.md") == "ONE\ntwo\nthree, hosted\nfour\nFIVE\n"
    copy = laptop.parent.parent / second["conflicts"][0]
    assert copy.read_text() == "ONE\ntwo\nthree, laptop\nfour\nFIVE\n"
    assert not list(hosted_view(hosted).rglob("*conflict*"))



async def test_failed_materialize_preserves_exposure_union(hosted, agent, monkeypatch):
    await ready(hosted, agent)
    await opened(hosted, agent)
    original = hosted.workspaces.views.materialize

    def fail(number, wiki, mode, **kw):
        if wiki["slug"] == "notes":
            raise OSError("Synthetic interrupted exposure")
        return original(number, wiki, mode, **kw)

    monkeypatch.setattr(hosted.workspaces.views, "materialize", fail)
    with pytest.raises(OSError):
        await hosted.workspaces.open(person(hosted), "notes")
    assert hosted.state.workspace_scope(1, 1)["wikis"] == ["garden", "notes"]
    hosted.state.set_grant("notes", "reader", "none")
    with pytest.raises(Denied):
        hosted.workspaces.scope(person(hosted), 1, 1)


async def test_archive_checkpoint_recovery_keeps_original_and_does_not_adopt(hosted, agent, broker, monkeypatch):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    page = hosted_view(hosted) / "garden/wiki/draft.md"
    page.write_text("Original unpublished text")
    await hosted.workspaces.stop(person(hosted), session["id"])
    await hosted.workspaces.resume(person(hosted), session["id"])
    agent.apply()
    observe(hosted, absent=True, old=1)
    checkpoint = hosted.state.checkpoint_workspace_reset

    def fail(number, epoch, phase, steps):
        if phase == "archive_pending" and steps["archived"]:
            raise OSError("Synthetic crash after archive before checkpoint")
        return checkpoint(number, epoch, phase, steps)

    monkeypatch.setattr(hosted.state, "checkpoint_workspace_reset", fail)
    await hosted.workspaces.reconcile()
    assert desired(hosted)["state"] == "stopped" and not page.exists()
    monkeypatch.setattr(hosted.state, "checkpoint_workspace_reset", checkpoint)
    await hosted.workspaces.reconcile()
    assert desired(hosted)["state"] == "running" and not page.exists()
    [original] = hosted_view(hosted).glob(".retained/garden/epoch-*/projection/wiki/draft.md")
    assert original.read_text() == "Original unpublished text"


async def test_publication_full_scope_loss_never_pushes_mixed_content(hosted, agent):
    await ready(hosted, agent)
    await opened(hosted, agent)
    await opened(hosted, agent, "notes")
    (hosted_view(hosted) / "garden/wiki/mixed.md").write_text("Mixed origin output")
    hosted.state.set_grant("notes", "reader", "none")
    assert await hosted.workspaces.edit_cycle(force=True) == []
    repo = hosted.git.sync(hosted.state.wiki("garden"))
    assert b"wiki/mixed.md" not in hosted.git.run(repo, "ls-tree", "-r", "--name-only", "HEAD")


async def test_historical_buffers_remain_preserved_and_block_new_storage_use(hosted, agent):
    await ready(hosted, agent)
    legacy = hosted.settings.state_dir / "drive-unpublished/wr1/garden/saved/draft.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("Historical original")
    await hosted.workspaces.open(person(hosted), "garden")
    await hosted.workspaces.reconcile()
    assert desired(hosted)["state"] == "stopped"
    assert legacy.read_text() == "Historical original"
    assert not (hosted_view(hosted) / "garden").exists()

async def test_rest_mcp_share_server_derived_binding_and_preserve_request_ids(hosted, agent, broker):
    await ready(hosted, agent)
    view = await opened(hosted, agent)
    base = "/api/workspace-sessions/" + view["id"]
    app = create_app(hosted.settings, hosted, FixtureVerifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url=hosted.settings.public_url) as client:
        headers = {"Authorization": "Bearer reader-token"}
        response = await client.post(base + "/conversation", headers=headers,
                                     json={"request_id": "a" * 32, "new_conversation": False})
        assert response.status_code == 200
        assert response.json()["conversation"] == "c" * 32
        response = await client.post(base + "/submit", headers=headers,
                                     json={"request_id": "b" * 32, "conversation": "c" * 32,
                                           "prompt": "é" * 32768})
        assert response.status_code == 200
        assert broker.calls[-1]["request_id"] == "b" * 32
        assert broker.calls[-1]["runtime"] == "wr1" and broker.calls[-1]["epoch"] == 1
        response = await client.post(base + "/submit", headers=headers,
                                     json={"request_id": "b" * 32, "conversation": "c" * 32,
                                           "prompt": "prompt", "subject": "owner"})
        assert response.status_code == 400
        stranger = {"Authorization": "Bearer stranger-token"}
        before = len(broker.calls)
        response = await client.post(base + "/events", headers=stranger,
                                     json={"request_id": "d" * 32, "conversation": "c" * 32, "after": 0})
        assert response.status_code == 403 and len(broker.calls) == before
        hosted.state.set_grant("garden", "reader", "none")
        response = await client.post(base + "/cancel", headers=headers,
                                     json={"request_id": "e" * 32, "conversation": "c" * 32, "turn": "b" * 32})
        assert response.status_code == 200 and response.json() == {"acknowledged": True}
    hosted.state.set_grant("garden", "reader", "write")
    hosted.state.projected("garden", "reader")
    async with Client(create_mcp(hosted, subject_provider=lambda: "reader")) as client:
        tools = {tool.name for tool in await client.list_tools()}
        assert {"wiki_session_conversation", "wiki_session_submit", "wiki_session_events",
                "wiki_session_cancel", "wiki_session_stop"} <= tools
        result = await client.call_tool("wiki_session_status", {"session_id": view["id"],
                                        "conversation": "c" * 32, "request_id": "f" * 32})
        assert not result.is_error
        assert broker.calls[-1]["request_id"] == "f" * 32


async def test_workload_agent_and_foreign_issuer_admission_stays_distinct(hosted, agent):
    await ready(hosted, agent)
    registered = await hosted.add_workload_agent("owner", "Intake", "intake-client", owner="reader")
    for subject in (registered["id"], "agent:" + "0" * 32, "client-intake-client"):
        with pytest.raises(Denied, match="for people"):
            person(hosted, subject)
    workload = WorkloadAccessToken(token="synthetic", client_id="intake-client", subject="client-intake-client",
                                   scopes=["wiki:access"], claims={"sub": "client-intake-client"},
                                   wiki_subject=registered["id"])
    with pytest.raises(Denied, match="for people"):
        hosted.workspaces.owner("reader", workload)
    foreign = AccessToken(token="synthetic", client_id="test-cli", subject="reader", scopes=["wiki:access"],
                          claims={"sub": "reader", "iss": "https://other.example.test"})
    with pytest.raises(Denied, match="for people"):
        hosted.workspaces.owner("reader", foreign)
    gateway = GatewayAccessToken(token="synthetic", client_id="trusted-gateway", subject="reader",
                                 scopes=["wiki:access"], claims={"sub": "reader"})
    assert hosted.workspaces.owner("reader", gateway).subject == "reader"


async def test_finalized_epoch_receipts_do_not_block_later_resets(hosted, agent, broker):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    await hosted.workspaces.stop(person(hosted), session["id"])
    agent.apply()
    observe(hosted, absent=True, old=1)
    await hosted.workspaces.reconcile()
    assert hosted.state.workspace_accounts(1)[0]["closed"]
    assert desired(hosted)["retiring_epochs"] == []
    receipt = hosted.workspaces.receipts / "wr1.e1.json"
    receipt.unlink()  # The guard no longer has an observation obligation for this epoch.
    await hosted.workspaces.resume(person(hosted), session["id"])
    await hosted.workspaces.reconcile()
    assert desired(hosted)["state"] == "running"
    assert hosted.state.workspace_reset(1)["phase"] == "active"


async def test_current_reset_keeps_retirement_observations_until_last_write(hosted, agent, broker, monkeypatch):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    await hosted.workspaces.stop(person(hosted), session["id"])
    agent.apply()
    observe(hosted, absent=True, old=1)
    archive = hosted.workspaces.views.archive_epoch

    def stale_during_archive(*args):
        archive(*args)
        path = hosted.workspaces.receipts / "wr1.e1.json"
        document = read_document(path)
        document["inspected_at"] -= 61
        write(path, document)

    monkeypatch.setattr(hosted.workspaces.views, "archive_epoch", stale_during_archive)
    await hosted.workspaces.reconcile()
    assert not hosted.state.workspace_accounts(1)[0]["closed"]
    assert desired(hosted)["retiring_epochs"] == [1]
    assert hosted.state.workspace_reset(1)["phase"] == "ready"
    observe(hosted, absent=True, old=1)
    await hosted.workspaces.reconcile()
    assert hosted.state.workspace_accounts(1)[0]["closed"]
    assert desired(hosted)["retiring_epochs"] == []


async def test_access_detection_stops_authority_when_backend_projection_failed(hosted, agent, monkeypatch):
    await ready(hosted, agent)
    await opened(hosted, agent)

    def fail(*args):
        raise OSError("Synthetic unavailable backend grant projection")

    monkeypatch.setattr(hosted.forgejo, "set_collaborator", fail)
    with pytest.raises(OSError):
        await hosted.share("owner", "garden", "reader", "none")
    assert desired(hosted)["state"] == "running"  # Detection below must not wait for reconciliation.
    [view] = await hosted.workspaces.list(person(hosted))
    assert view["wiki"] is None and view["unpublished_pages"] == 0
    assert desired(hosted)["state"] == "stopped"
    assert hosted.state.workspace_accounts(1)[0]["retired"]


async def test_suspended_owner_entry_retires_authority_before_refusal(hosted, agent):
    await ready(hosted, agent)
    await opened(hosted, agent)
    hosted.state.set_user_status("reader", True)
    with pytest.raises(Denied):
        person(hosted)
    assert desired(hosted)["state"] == "stopped"


@pytest.mark.parametrize("operation,loss", [("events", "read"), ("events", "copy"),
    ("events", "retained_scope"), ("events", "readiness"), ("events", "epoch"),
    ("status", "read"), ("submit", "copy"), ("list", "read")])
async def test_browser_final_identity_wait_fences_prepared_disclosure(hosted, agent, broker, monkeypatch,
                                                                    operation, loss):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    original = desired(hosted)
    if loss == "retained_scope":
        other = await opened(hosted, agent, "notes")
        await hosted.workspaces.stop(person(hosted), other["id"])
        agent.apply()
        observe(hosted, absent=True, old=1)
        await hosted.workspaces.reconcile()
        agent.apply()
        observe(hosted)
    ws = hosted.workspaces
    hosted.state.bind_workspace_conversation("c" * 32, 1, session["id"], 1)
    broker.context_epoch = 1
    prior_result = broker._result

    async def with_output(request):
        result = await prior_result(request)
        if request["operation"] == "events":
            event = next(copy.deepcopy(row["value"]["result"]["events"][0]) for row in FIXTURES["valid"]
                         if row["kind"] == "control_result" and row["value"]["operation"] == "events")
            event.update(conversation="c" * 32, turn="d" * 32, type="text",
                         payload={"text": "Protected synthetic event"})
            event["acceptance"]["origin"] = {"runtime": "wr1", "session": session["id"],
                                                 "epoch": 1, "generation": original["generation"]}
            return {"events": [event], "next": 1, "has_more": False}
        return result

    monkeypatch.setattr(broker, "_result", with_output)

    class FinalWaitVerifier(FixtureVerifier):
        calls = 0

        async def verify_token(self, token):
            access = await super().verify_token(token)
            self.calls += 1
            if self.calls == 2:
                await asyncio.sleep(0)  # The final browser identity operation yields after dispatch.
                if loss == "read":
                    hosted.state.set_grant("garden", "reader", "none")
                elif loss == "copy":
                    hosted.state.set_copy_setting("wiki", "garden", False)
                elif loss == "retained_scope":
                    hosted.state.set_grant("notes", "reader", "none")
                elif loss == "readiness":
                    (ws.readiness / "wr1" / (session["id"] + ".json")).unlink()
                else:
                    await ws._stage(1, {}, rotate=True)
            access.claims["exp"] = int(time.time()) + 900
            return access

    settings = replace(hosted.settings, web_client_id="test-cli",
                       web_session_key="synthetic-session-key-32-characters-minimum")
    verifier = FinalWaitVerifier()
    app = create_app(settings, hosted, verifier)
    web = app.state.web
    cookie, payload = web.store.create_session(ISSUER, "reader", {"access_token": "reader-token",
                                                                 "expires_at": time.time() + 900})
    headers = {"Origin": settings.public_url, "X-CSRF-Token": payload["csrf"]}
    before = len(broker.calls)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url,
                                 cookies={web.cookie: cookie}) as client:
        if operation == "list":
            response = await client.get("/ui/api/workspace-sessions")
            assert response.status_code == 200
            assert all(row["wiki"] is None and row["unpublished_pages"] == 0 for row in response.json())
        else:
            data = {"request_id": "e" * 32, "conversation": "c" * 32}
            if operation == "events":
                data["after"] = 0
            elif operation == "submit":
                data["prompt"] = "A synthetic prompt"
            response = await client.post(f"/ui/api/workspace-sessions/{session['id']}/{operation}",
                                         headers=headers, json=data)
            assert response.status_code in (403, 409, 503)
            assert "Protected synthetic event" not in response.text and "next" not in response.json()
            if loss in ("read", "copy", "retained_scope"):
                assert response.status_code == 403 and response.json()["access_lost"]
    assert verifier.calls == 2
    assert len(broker.calls) == before + (operation != "list")  # Never redispatch to revalidate.
    if loss in ("read", "copy", "epoch"):
        assert desired(hosted)["state"] == "stopped"


async def test_hosted_guides_use_projection_mode_for_a_writer(hosted, agent):
    await ready(hosted, agent)
    views = hosted.workspaces.views
    assert views.materialize(1, hosted.state.wiki("garden"), "read", role="write")
    await hosted._write_drive_status(views, 1, "reader")
    root = views.person_root(1)
    wiki_guide = (root / "garden/AGENTS.md").read_text()
    drive_guide = (root / "AGENTS.md").read_text()
    assert "Drive role: **write**. View mode: **read**." in wiki_guide
    assert "(write) · read view" in drive_guide
    for guide in (wiki_guide, drive_guide):
        assert "`wiki/` and `output/` are read-only" in guide
        assert "`raw/` is read-only" in guide
        assert "Copy new source files" not in guide


async def test_hosted_raw_refresh_reuses_copies_by_oid_and_stat(hosted, agent, monkeypatch):
    await ready(hosted, agent)
    slug = "garden"
    path = "raw/original.txt"
    commit(hosted, slug, path, "Synthetic original\n")
    await hosted.refresh_drive(slug)
    await opened(hosted, agent)
    views = hosted.workspaces.views
    live = views.person_root(1) / slug / path
    original_inode = live.stat().st_ino
    source = views.shared / slug / path
    assert not live.samefile(source)
    copied = []
    read = Path.open

    def track(file, *args, **kwargs):
        if file == source or file == live:
            copied.append(file)
        return read(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track)
    commit(hosted, slug, "wiki/revision.md", "# Synthetic revision\n")
    await hosted.refresh_drive(slug)
    await hosted.workspaces.reconcile()
    assert not copied and live.stat().st_ino == original_inode
    commit(hosted, slug, path, "New accepted original\n")
    await hosted.refresh_drive(slug)
    await hosted.workspaces.reconcile()
    assert copied == [source]
    assert live.read_text() == "New accepted original\n"
    live.chmod(0o600)
    live.write_text("Changed copy\n")
    live.chmod(0o444)
    copied.clear()
    commit(hosted, slug, "wiki/revision.md", "# Another revision\n")
    await hosted.refresh_drive(slug)
    await hosted.workspaces.reconcile()
    assert copied == [source]
    assert live.read_text() == "New accepted original\n"


async def test_hosted_publication_continues_when_drop_scan_and_status_fail(hosted, agent, monkeypatch):
    await ready(hosted, agent)
    await opened(hosted, agent)
    page = hosted_view(hosted) / "garden/wiki/review.md"
    page.write_text("# Still publishes\n")

    async def fail(*_args, **_kwargs):
        raise OSError("Synthetic drive error")

    monkeypatch.setattr(hosted, "drive_drop_cycle", fail)
    monkeypatch.setattr(hosted, "_write_drive_status", fail)
    result = await hosted.workspaces.edit_cycle(force=True)
    assert result[0]["published"] == ["wiki/review.md"]
    assert {row["path"] for row in hosted.drive_attention_rows("reader")} == {"Drop scan", "Status page write"}
    await asyncio.gather(*hosted.tasks)


async def test_stop_on_already_closed_session_is_noop(hosted, agent, broker):
    await ready(hosted, agent)
    session = await opened(hosted, agent)
    owner = person(hosted)
    await hosted.workspaces.stop(owner, session["id"])
    agent.apply()
    observe(hosted, absent=True, old=1)
    await hosted.workspaces.reconcile()
    hosted.state.set_workspace_session(session["id"], state="closed")
    runtime_before = hosted.state.workspace_runtime_number(1)
    broker_calls_before = len(broker.calls)

    result = await hosted.workspaces.stop(owner, session["id"])

    assert result == {"acknowledged": True}
    assert hosted.state.workspace_session(session["id"])["state"] == "closed"
    runtime_after = hosted.state.workspace_runtime_number(1)
    assert runtime_after["epoch"] == runtime_before["epoch"]
    assert runtime_after["generation"] == runtime_before["generation"]
    assert len(broker.calls) == broker_calls_before
