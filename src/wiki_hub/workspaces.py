"""Human-owned hosted projections and canonical broker conversation controls."""

import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

from .auth import WorkloadAccessToken
from .drive import (
    RUNTIME_GID_BASE,
    SESSION_UID_BASE,
    DriveError,
    DriveUnavailable,
    EditBuffer,
    runtime_group,
    session_account,
)
from .gitstore import ContentError
from .lifecycle import Denied
from .state import now as stamp
from .workspace_authority import Authority
from .workspace_protocol import BrokerClient, ControlError, read_document, valid

log = logging.getLogger(__name__)
PERMIT_SECONDS = 300
RENEW_SECONDS = 45
RECONCILE_SECONDS = 15
FRESH_SECONDS = 60
SKEW_SECONDS = 30
REFUSED = "No access to this workspace."
HUMANS_ONLY = "Hosted workspaces are for people; agents and workloads are refused."
DESIRED_SCHEMA = "wiki-hub.runtime-desired/2"
RECEIPT_SCHEMA = "fleet-runtime.receipt/2"
SESSION_ID = re.compile(r"[0-9a-f]{16}")
CONTROL_ID = re.compile(r"[0-9a-f]{32}")
read_json = read_document


@dataclass(frozen=True)
class Owner:
    issuer: str
    subject: str


def parse_receipt(value, runtime, epoch, sessions, now):
    if (not valid("receipt", value) or value["runtime"] != runtime or value["epoch"] != epoch
            or not now - FRESH_SECONDS <= value["inspected_at"] <= now + SKEW_SECONDS
            or len(set(value["reasons"])) != len(value["reasons"])):
        return None
    absent = value["container_absent"] and value["mount_client_absent"]
    if ((value["state"] == "absent") != (absent and not value["reasons"])
            or (value["state"] == "pending" and not value["reasons"])
            or (value["state"] == "running" and (value["container_absent"] or value["reasons"]))):
        return None
    return value


class Workspaces:
    def __init__(self, service):
        self.service, self.state, self.settings = service, service.state, service.settings
        self.enabled = self.settings.workspace_sessions
        self.lock = asyncio.Lock()
        self.authority_lock = threading.RLock()
        self.reset_locks = {}
        self.clock = time.time
        if self.enabled:
            self.runtime_dir = Path(self.settings.workspace_runtime_dir)
            self.receipts = Path(self.settings.workspace_receipts_dir) / "receipts"
            self.readiness = Path(self.settings.workspace_readiness_dir)
            self.authority = Authority(self)
            self.broker = BrokerClient(self.settings.workspace_broker_socket)
            self.views.hosted_write_gate = self.authority.storage

    @property
    def views(self):
        return self.service.drive.hosted

    def prepare(self):
        for name, mode in (("desired", 0o750), ("mount-secrets", 0o700)):
            (self.runtime_dir / name).mkdir(mode=mode, parents=True, exist_ok=True)

    def now(self):
        return int(self.clock())

    @staticmethod
    def owner_record(record):
        return Owner(record["issuer"], record["subject"])

    def owner(self, subject, access=None, *, cleanup=False):
        issuer = self.settings.oidc_issuer
        if (isinstance(access, WorkloadAccessToken) or not isinstance(subject, str) or not subject
                or subject.startswith(("agent:", "client-", "storage:"))
                or (access is not None and access.claims.get("iss", issuer) != issuer)):
            raise Denied(HUMANS_ONLY)
        if not cleanup:
            self.retire_lost_access(subject)
            self.service.require_active(subject)
        return Owner(issuer, subject)

    def decide(self, subject, slug) -> Literal["read", "write"] | None:
        mode = self._decision(subject, slug)
        self.retire_lost_access(subject)
        return mode

    def _decision(self, subject, slug) -> Literal["read", "write"] | None:
        try:
            self.service.allowed(subject, slug, "read")
            if not self.service.copies_allowed(subject, slug):
                return None
        except (Denied, ContentError):
            return None
        try:
            self.service.allowed(subject, slug, "write")
        except (Denied, ContentError):
            return "read"
        return "write"

    def retire_lost_access(self, subject):
        """Withdraw authority durably at detection, independently of backend delivery."""
        if not self.enabled:
            return
        with self.authority_lock:
            runtime = self.state.workspace_runtime(self.settings.oidc_issuer, subject)
            if not runtime or runtime["state"] != "running":
                return
            rows = self.state.workspace_sessions(runtime=runtime["number"])
            modes = {row["id"]: self._decision(subject, row["wiki"])
                     if row["state"] == "active" and row["mode"] else None
                     for row in rows}
            scope = self.state.workspace_scope(runtime["number"], runtime["epoch"])
            scope_lost = (not scope or not scope["wikis"] or scope["issuer"] != runtime["issuer"]
                          or scope["subject"] != subject
                          or any(self._decision(subject, wiki) is None for wiki in scope["wikis"]))
            if not scope_lost and all(row["mode"] == modes[row["id"]] for row in rows):
                return
            self.state.workspace_transition(runtime["number"], modes, hold=True, rotate=True, reset=True)
            # No projection, storage permit or account publisher is needed to stop.
            self._issue_desired(runtime["number"], False)

    def _require_enabled(self):
        if not self.enabled:
            raise ContentError("This server does not offer hosted workspace sessions.")

    def _require_file_server(self):
        observed = self.views.observed()
        if not observed or observed["age"] > FRESH_SECONDS or not observed["agent"]:
            raise DriveUnavailable("The file server is not reporting hosted workspace accounts.")

    def _canonical_slug(self, name):
        if isinstance(name, str) and self.state.wiki(name) and self.service.resolve_wiki(name) == name:
            return name
        raise Denied(REFUSED)

    def _own(self, owner, identifier):
        session = (self.state.workspace_session(identifier)
                   if isinstance(identifier, str) and SESSION_ID.fullmatch(identifier) else None)
        if session is None or (session["issuer"], session["subject"]) != (owner.issuer, owner.subject):
            raise Denied(REFUSED)
        return session

    def scope(self, owner, runtime, epoch, *, historical=False):
        scope = self.state.workspace_scope(runtime, epoch)
        if (not scope or (scope["issuer"], scope["subject"]) != (owner.issuer, owner.subject)
                or not scope["wikis"] or (historical and not scope["complete"])
                or any(self.decide(owner.subject, wiki) is None for wiki in scope["wikis"])):
            raise Denied(REFUSED)
        return scope

    def _reset_pending(self, number):
        reset = self.state.workspace_reset(number)
        return reset and reset["phase"] != "active"

    async def open(self, owner, wiki):
        self._require_enabled()
        slug = self._canonical_slug(wiki)
        if self.decide(owner.subject, slug) is None:
            raise Denied(REFUSED)
        self.authority.admission(owner, [slug])
        self._require_file_server()
        async with self.service.access_lock(slug), self.service.drive_lock(slug):
            mode = self.decide(owner.subject, slug)
            if mode is None:
                raise Denied(REFUSED)
            session = next((row for row in self.state.workspace_sessions(
                issuer=owner.issuer, subject=owner.subject, wiki=slug) if row["state"] != "closed"), None)
            if session is None:
                runtime = self.state.workspace_runtime(owner.issuer, owner.subject, create=True)
                self.authority.storage(runtime["number"])
                session = self.state.add_workspace_session(secrets.token_hex(8), owner.issuer, owner.subject,
                                                          slug, runtime["number"])
            elif session["state"] == "stopped":
                self.state.set_workspace_session(session["id"], state="active", stopped_generation=None)
            await self._admit(session, mode)
        return await self._view(self.state.workspace_session(session["id"]))

    async def resume(self, owner, identifier):
        session = self._own(owner, identifier)
        return await self.open(owner, session["wiki"])

    async def list(self, owner):
        self._require_enabled()
        rows = self.state.workspace_sessions(issuer=owner.issuer, subject=owner.subject)
        views = [await self._view(row) for row in rows]
        return [self._fence_view(view, row) for view, row in zip(views, rows, strict=True)]

    async def stop(self, owner, identifier):
        self._require_enabled()
        session = self._own(owner, identifier)
        runtime = self.state.workspace_runtime_number(session["runtime"])
        # Retirement cannot wait for admission/storage/broker availability.
        async with self.service.access_lock(session["wiki"]), self.service.drive_lock(session["wiki"]), self.lock:
            current = self.state.workspace_session(identifier)
            if not current or current["state"] == "closed":
                return {"acknowledged": True}
            self.state.set_workspace_session(identifier, state="stopped")
            change = await self._stage(session["runtime"], {identifier: None})
            self.state.set_workspace_session(identifier, stopped_generation=change["generation"])
        try:
            await self._broker_cleanup(owner, session, runtime, "stop", secrets.token_hex(16))
        except (ControlError, DriveError):
            pass  # Guard retirement and external expiry continue independently.
        return {"acknowledged": True}

    async def _broker_cleanup(self, owner, session, runtime, operation, request_id, **data):
        self._own(owner, session["id"])
        request = {"schema": "wiki-hub.runtime-control/1", "operation": operation, "request_id": request_id,
                   "runtime": runtime_group(session["runtime"]), "session": session["id"],
                   "epoch": session["epoch"] or max(1, runtime["epoch"]),
                   "generation": max(1, runtime["generation"]), **data}
        await self.broker.call(request)
        return {"acknowledged": True}

    async def cancel(self, owner, identifier, request_id, conversation, turn):
        self._require_enabled()
        session = self._own(owner, identifier)
        runtime = self.state.workspace_runtime_number(session["runtime"])
        try:
            await self._broker_cleanup(owner, session, runtime, "cancel", request_id,
                                       conversation=conversation, turn=turn)
        except ControlError as exc:
            if exc.status == 400:
                raise
        return {"acknowledged": True}

    async def policy_changed(self, slugs):
        for slug in sorted(set(slugs)):
            async with self.service.drive_lock(slug):
                await self.project(slug)

    async def project(self, slug):
        if not self.enabled:
            return
        async with self.lock:
            for runtime in self.state.workspace_runtimes():
                rows = self.state.workspace_sessions(runtime=runtime["number"])
                if not any(row["wiki"] == slug for row in rows):
                    continue
                modes = {row["id"]: self._decision(row["subject"], row["wiki"])
                         if row["state"] == "active" else None for row in rows}
                if any(row["mode"] != modes[row["id"]] for row in rows):
                    await self._stage(runtime["number"], modes)
                elif any(row["wiki"] == slug and row["mode"] == "read" and
                         (projected := self.views.view_state(runtime["number"], slug))
                         and projected["mode"] == "contribute"
                         and not self.service._still_allowed(row["subject"], slug, minimum="contribute")
                         for row in rows):
                    # A read-mode runtime can still have a contributor's sticky raw tree.
                    await self._stage(runtime["number"], modes, rotate=True)
                # Content/label refresh happens outside callback locks in reconcile.

    async def _admit(self, session, mode):
        async with self.lock:
            runtime = self.state.workspace_runtime_number(session["runtime"])
            if (runtime["state"] == "running" and not self._reset_pending(runtime["number"])
                    and session["mode"] in (None, mode) and self._fresh(runtime["number"])):
                await self._materialize(runtime, session, mode)
                with self.authority_lock:
                    current = self.state.workspace_runtime_number(runtime["number"])
                    if current["epoch"] != runtime["epoch"] or current["state"] != "running":
                        raise Denied(REFUSED)
                    change = self.state.workspace_transition(runtime["number"], {session["id"]: mode})
                await self._apply_accounts(change)
                await self._write_desired(change["runtime"], True)
            else:
                await self._stage(runtime["number"], {session["id"]: mode})

    async def _stage(self, number, modes, *, rotate=False):
        rows = self.state.workspace_sessions(runtime=number)
        modes = {**modes, **{row["id"]: None for row in rows if row["state"] != "active"}}
        pending = self.state.workspace_reset(number)
        current = {row["id"]: row["mode"] for row in rows if row["mode"]}
        target = {key: value for key, value in {**current, **modes}.items() if value}
        if pending and pending["phase"] != "active" and pending["targets"] == target and not rotate:
            return self.state.workspace_runtime_number(number)
        with self.authority_lock:
            change = self.state.workspace_transition(number, modes, hold=True, rotate=True, reset=True)
            stopped = self._issue_desired(number, False)
        await self._apply_accounts(change)
        return stopped

    async def _apply_accounts(self, change):
        if change["account"]:
            await self.service._thread(self._issue_account, change["account"])
        if change["retired"]:
            await self.service._thread(self._discard_account, change["retired"])
        if change["account"] or change["retired"]:
            await self._publish_accounts()

    async def _materialize(self, runtime, session, mode):
        number, epoch, slug = runtime["number"], runtime["epoch"], session["wiki"]
        owner = self.owner_record(session)
        if self.decide(owner.subject, slug) != mode:
            raise Denied(REFUSED)
        self.authority.admission(owner, [slug])
        self.authority.storage(number)
        self.state.workspace_exposure(number, epoch, slug)
        wiki = self.state.wiki(slug)
        role = self.service._drive_role(owner.subject, wiki)
        view_mode = "contribute" if mode == "read" and role == "contribute" else mode
        if not await self.service._thread(partial(self.views.materialize, number, wiki, view_mode,
                                                 label=wiki["title"], role=role)):
            raise DriveUnavailable("Accepted wiki source is not ready for a hosted projection.")
        if self.state.workspace_runtime_number(number)["epoch"] != epoch or self.decide(owner.subject, slug) != mode:
            raise Denied(REFUSED)
        state = self.views.view_state(number, slug)
        self.views.save_view_state(number, slug, {**state, "hosted_epoch": epoch})
        self.state.workspace_exposed(number, epoch, slug)
        await self.service._drive_step(self.views, number, owner.subject, None, "Status page write",
                                       self.service._write_drive_status, self.views, number, owner.subject)

    def _current_reset(self, reset):
        current = self.state.workspace_reset(reset["runtime"])
        if current is None or current["epoch"] != reset["epoch"]:
            raise DriveUnavailable("This workspace transition was superseded.")
        return current

    async def _reset(self, number):
        async with self.reset_locks.setdefault(number, asyncio.Lock()):
            reset = self.state.workspace_reset(number)
            if not reset or reset["phase"] == "active":
                return
            now, observed = self.now(), self.views.observed()
            for account in self.state.workspace_accounts(number):
                if (not account["closed"] and account["epoch"] < reset["epoch"]
                        and self._epoch_reasons(account, now, observed)):
                    return
            self.authority.storage(number)
            self._current_reset(reset)
            steps = reset["steps"]
            if reset["phase"] == "fence_pending":
                self.state.checkpoint_workspace_reset(number, reset["epoch"], "archive_pending", steps)
            reset = self._current_reset(reset)
            sessions = self.state.workspace_sessions(runtime=number)
            old_wikis = set(self.views.view_wikis(number)) | {row["wiki"] for row in sessions}
            for area in ("parked", "unpublished", "retained"):
                root = self.views.storage_area(number, area)
                if root.is_dir():
                    old_wikis.update(path.name for path in root.iterdir()
                                     if re.fullmatch(r"[a-z][a-z0-9-]*", path.name))
            if reset["phase"] == "archive_pending":
                for slug in sorted(old_wikis - set(steps["archived"])):
                    async with self.service.access_lock(slug), self.service.drive_lock(slug):
                        self._current_reset(reset)
                        self.authority.storage(number)
                        # Recheck every old writer/engine/CIFS fence immediately before the write.
                        if any(self._epoch_reasons(account, self.now(), self.views.observed()) for account
                               in self.state.workspace_accounts(number)
                               if not account["closed"] and account["epoch"] < reset["epoch"]):
                            return
                        scope = self.state.workspace_scope(number, reset["previous_epoch"])
                        await self.service._thread(self.views.archive_epoch, number, slug,
                                                   reset["previous_epoch"], reset["epoch"], scope)
                        self._current_reset(reset)
                        steps["archived"].append(slug)
                        self.state.checkpoint_workspace_reset(number, reset["epoch"], "archive_pending", steps)
                self.state.checkpoint_workspace_reset(number, reset["epoch"], "materialize_pending", steps)
            reset = self._current_reset(reset)
            if reset["phase"] == "materialize_pending":
                for identifier, mode in sorted(reset["targets"].items()):
                    session = self.state.workspace_session(identifier)
                    if (not session or session["state"] != "active"
                            or self.decide(session["subject"], session["wiki"]) != mode):
                        return  # A policy callback will stage the next conservative transition.
                    if identifier in steps["materialized"]:
                        continue
                    async with self.service.access_lock(session["wiki"]), self.service.drive_lock(session["wiki"]):
                        self._current_reset(reset)
                        runtime = self.state.workspace_runtime_number(number)
                        await self._materialize(runtime, session, mode)
                        self._current_reset(reset)
                        steps["materialized"].append(identifier)
                        self.state.checkpoint_workspace_reset(number, reset["epoch"], "materialize_pending", steps)
                self.state.checkpoint_workspace_reset(number, reset["epoch"], "ready", steps)
            reset = self._current_reset(reset)
            if reset["phase"] == "ready":
                async with self.lock:
                    self._current_reset(reset)
                    with self.authority_lock:
                        if reset["targets"] and not self._fresh(number, allow_reset=True):
                            return
                        accounts = [account for account in self.state.workspace_accounts(number)
                                    if not account["closed"] and account["epoch"] < reset["epoch"]]
                        if any(self._epoch_reasons(account, self.now(), self.views.observed()) for account in accounts):
                            return
                        for account in accounts:
                            self.state.seal_workspace_scope(number, account["epoch"])
                            self.state.close_workspace_account(account["number"])
                        if not reset["targets"]:
                            self.state.checkpoint_workspace_reset(number, reset["epoch"], "active", steps)
                            return
                        change = self.state.workspace_transition(number, reset["targets"], activate=True)
                    await self._apply_accounts(change)
                    await self._write_desired(change["runtime"], True)

    def _fresh(self, number, *, allow_reset=False):
        runtime = self.state.workspace_runtime_number(number)
        if not allow_reset and self._reset_pending(number):
            return False
        rows = [row for row in self.state.workspace_sessions(runtime=number) if row["mode"]]
        if any(row["state"] != "active" or self.decide(row["subject"], row["wiki"]) != row["mode"] for row in rows):
            return False
        self.authority.admission(self.owner_record(runtime), [row["wiki"] for row in rows])
        self.authority.storage(number)
        return True

    def _issue_account(self, number):
        password = secrets.token_urlsafe(32)
        self._write_file(self.runtime_dir / "mount-secrets" / session_account(number),
                         f"username={session_account(number)}\npassword={password}\n".encode(), 0o600)
        self.views.write_secret(number, password, session_account)

    def _discard_account(self, number):
        self.views.discard_secret(number, session_account)
        (self.runtime_dir / "mount-secrets" / session_account(number)).unlink(missing_ok=True)

    async def _publish_accounts(self):
        generation = await self.service._publish_drive_accounts(bump=True)
        self.state.retire_workspace_accounts(generation)

    def accounts(self):
        if not self.enabled:
            return (), ()
        runtimes, sessions = set(), []
        for account in self.state.workspace_accounts():
            if account["closed"]:
                continue
            runtimes.add(account["runtime"])
            if not account["retired"]:
                status = self.state.user_status(self.state.workspace_runtime_number(account["runtime"])["subject"])
                sessions.append({"number": account["number"], "runtime": account["runtime"],
                                 "active": not status["suspended"] and not status["pending"]})
        return sorted(runtimes), sessions

    async def _write_desired(self, runtime, fresh, *, acknowledge=False):
        with self.authority_lock:
            return self._issue_desired(runtime["number"], fresh)

    def _issue_desired(self, number, fresh):
        runtime = self.state.workspace_runtime_number(number)
        now = self.now()
        if runtime["state"] == "running":
            if not fresh or not self._fresh(runtime["number"]):
                return runtime
            current = self.state.workspace_runtime_number(number)
            if current["state"] != "running" or current["epoch"] != runtime["epoch"]:
                return current
            self.authority.storage(runtime["number"])
            expires = now + PERMIT_SECONDS
        else:
            expires = now + PERMIT_SECONDS
        runtime = self.state.issue_workspace_desired(runtime["number"], now, expires)
        members = [row for row in self.state.workspace_sessions(runtime=runtime["number"]) if row["mode"]]
        retiring = sorted(row["epoch"] for row in self.state.workspace_accounts(runtime["number"])
                          if row["retired"] and not row["closed"])
        account = runtime["account"]
        document = {
            "schema": DESIRED_SCHEMA, "runtime": runtime_group(runtime["number"]),
            "owner": {"issuer": runtime["issuer"], "subject": runtime["subject"]}, "profile": runtime["profile"],
            "epoch": runtime["epoch"], "generation": runtime["generation"],
            "issued_at": runtime["issued_at"], "expires_at": runtime["expires_at"], "state": runtime["state"],
            "group": {"name": runtime_group(runtime["number"]), "gid": RUNTIME_GID_BASE + runtime["number"]},
            "account": ({"name": session_account(account), "uid": SESSION_UID_BASE + account}
                        if runtime["state"] == "running" else None),
            "workspaces": [{"session": row["id"], "wiki": row["wiki"], "mode": row["mode"]}
                           for row in sorted(members, key=lambda row: row["id"]) if runtime["state"] == "running"],
            "retiring_epochs": retiring,
        }
        if not valid("desired", document):
            raise DriveUnavailable("Hosted desired authority failed canonical validation.")
        self._write_file(self.runtime_dir / "desired" / f"wr{runtime['number']}.json",
                         json.dumps(document, sort_keys=True).encode(), 0o644)
        return runtime
    @staticmethod
    def _write_file(path, data, mode):
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".wiki-hub-")
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), mode)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _receipt(self, number, epoch, now, sessions=frozenset()):
        path = self.receipts / f"wr{number}.e{epoch}.json"
        return parse_receipt(read_document(path, trusted=True), runtime_group(number), epoch, sessions, now)

    def _epoch_reasons(self, account, now, observed):
        reasons = set()
        receipt = self._receipt(account["runtime"], account["epoch"], now)
        if receipt is None:
            reasons.add("observation_stale")
        elif receipt["state"] == "running":
            reasons.add("runtime_present")
            if not receipt["mount_client_absent"]:
                reasons.add("mount_client_present")
        elif receipt["state"] == "pending":
            reasons.update(receipt["reasons"])
        if (not account["retired"] or account["retired_generation"] is None or not observed
                or observed["age"] > FRESH_SECONDS or not observed["agent"]
                or observed["generation"] < account["retired_generation"]):
            reasons.add("observation_stale")
        else:
            seen = observed["sessions"].get(session_account(account["number"]), {})
            if seen.get("password") or seen.get("connected"):
                reasons.add("file_session_present")
        return reasons

    def _closing_reasons(self, session, now, observed):
        reasons = set()
        if session["wiki"] in self.views.view_wikis(session["runtime"]):
            reasons.add("projection_not_retired")
        if session["epoch"] is not None:
            for account in self.state.workspace_accounts(session["runtime"]):
                if account["epoch"] <= session["epoch"] and not account["closed"]:
                    reasons |= self._epoch_reasons(account, now, observed)
        return sorted(reasons)

    def _ready(self, owner, session):
        runtime = self.state.workspace_runtime_number(session["runtime"])
        scope = self.scope(owner, runtime["number"], runtime["epoch"])
        admission = self.authority.admission(owner, scope["wikis"])
        self.authority.storage(runtime["number"])
        now = self.now()
        if (session["state"] != "active" or not session["mode"] or runtime["state"] != "running"
                or self._reset_pending(runtime["number"]) or not self._fresh(runtime["number"])):
            raise ControlError("recovery_pending", 503, True)
        desired = read_document(self.runtime_dir / "desired" / f"wr{runtime['number']}.json")
        if (not valid("desired", desired) or desired["state"] != "running"
                or desired["owner"] != {"issuer": owner.issuer, "subject": owner.subject}
                or desired["epoch"] != runtime["epoch"] or desired["generation"] != runtime["generation"]
                or not desired["issued_at"] <= now + 30 or now - desired["issued_at"] > 90
                or not now < desired["expires_at"] <= desired["issued_at"] + PERMIT_SECONDS
                or {"session": session["id"], "wiki": session["wiki"], "mode": session["mode"]}
                not in desired["workspaces"]):
            raise ControlError("stale_authority", 409)
        receipt = self._receipt(runtime["number"], runtime["epoch"], now)
        ready = read_document(self.readiness / runtime_group(runtime["number"]) / (session["id"] + ".json"))
        if (receipt is None or receipt["state"] != "running"
                or receipt["applied_generation"] != runtime["generation"]
                or (receipt["expiry_armed_until"] or 0) < min(desired["expires_at"], admission["expires_at"])
                or not valid("readiness", ready) or ready["state"] != "ready" or ready["reason"] != "none"
                or ready["runtime"] != runtime_group(runtime["number"]) or ready["session"] != session["id"]
                or ready["epoch"] != runtime["epoch"] or ready["applied_generation"] != runtime["generation"]
                or not now - FRESH_SECONDS <= ready["observed_at"] <= now + SKEW_SECONDS):
            raise ControlError("unavailable", 503, True)
        return runtime

    def _cleanup_view(self, session):
        reasons = (self._closing_reasons(session, self.now(), self.views.observed())
                   if session["state"] != "closed" else [])
        return {"id": session["id"], "wiki": None, "mode": None,
                "status": "closing" if reasons else "closed", "reasons": reasons, "unpublished_pages": 0}

    def _fence_view(self, view, session):
        current = self.state.workspace_session(session["id"])
        if self.decide(current["subject"], current["wiki"]) is None:
            return self._cleanup_view(current)
        runtime = self.state.workspace_runtime_number(current["runtime"])
        try:
            if session["epoch"] and session["epoch"] != runtime["epoch"]:
                self.scope(self.owner_record(session), session["runtime"], session["epoch"],
                           historical=session["epoch"] != runtime["epoch"])
            if view["status"] == "running":
                self._ready(self.owner_record(current), current)
            elif current["epoch"] and self.state.workspace_scope(current["runtime"], current["epoch"]):
                self.scope(self.owner_record(current), current["runtime"], current["epoch"],
                           historical=current["epoch"] != runtime["epoch"])
        except (Denied, DriveError, ControlError):
            return self._cleanup_view(current)
        if any(current[key] != session[key] for key in ("state", "mode", "epoch")):
            return {**self._cleanup_view(current), "wiki": current["wiki"], "status": "starting"}
        return view

    async def _view(self, session):
        owner = self.owner_record(session)
        if self.decide(owner.subject, session["wiki"]) is None:
            return self._cleanup_view(session)
        view = {"id": session["id"], "wiki": session["wiki"], "mode": session["mode"],
                "status": "starting" if session["state"] == "active" else "closed",
                "reasons": [], "unpublished_pages": 0}
        if self._reset_pending(session["runtime"]):
            return self._fence_view(view, session)
        try:
            runtime = self._ready(owner, session)
        except Denied:
            return self._cleanup_view(session)
        except (ControlError, DriveError):
            return self._fence_view(view, session)
        view["status"] = "running"
        view["epoch"] = runtime["epoch"]
        if session["mode"] == "write":
            state = self.views.view_state(session["runtime"], session["wiki"])
            if state and state.get("hosted_epoch") == runtime["epoch"]:
                scan = await self.service._thread(self.views.scan, session["runtime"], session["wiki"], dict(state))
                view["unpublished_pages"] = len(scan["edits"])
        return self._fence_view(view, session)

    async def conversation(self, owner, identifier, operation, request_id, **data):
        self._require_enabled()
        if operation not in {"open", "status", "submit", "events"}:
            raise ContentError("No such conversation operation.")
        session = self._own(owner, identifier)
        if self.decide(owner.subject, session["wiki"]) is None:
            raise Denied(REFUSED)
        runtime = self._ready(owner, session)
        context_epoch = None
        if operation in ("submit", "events"):
            context_epoch = self.state.workspace_conversation(data.get("conversation"), runtime["number"], identifier)
            if context_epoch is None:
                raise ControlError("not_found", 404)
            if operation == "submit" and context_epoch != runtime["epoch"]:
                raise ControlError("conflict", 409)
            if operation == "events":
                try:
                    self.scope(owner, runtime["number"], context_epoch, historical=context_epoch != runtime["epoch"])
                except Denied:
                    raise ControlError("authority_denied", 403) from None
        request = {"schema": "wiki-hub.runtime-control/1", "operation": operation, "request_id": request_id,
                   "runtime": runtime_group(session["runtime"]), "session": identifier,
                   "epoch": runtime["epoch"], "generation": runtime["generation"], **data}
        try:
            result = await self.broker.call(request)
        except ControlError:
            # Denial/revocation that occurred during the call wins over its error.
            self._ready(owner, self._own(owner, identifier))
            raise
        current = self._ready(owner, self._own(owner, identifier))
        if (current["epoch"], current["generation"]) != (runtime["epoch"], runtime["generation"]):
            raise ControlError("stale_authority", 409)
        turns = self._disclosure_scopes(owner, runtime, operation, result, context_epoch)
        for turn in turns:
            try:
                self.state.bind_workspace_turn(runtime["number"], identifier, turn["conversation"],
                                               turn["turn"], turn["acceptance"])
            except ValueError:
                raise ControlError() from None
        if operation in ("open", "status"):
            try:
                self.state.bind_workspace_conversation(result["conversation"], runtime["number"], identifier,
                                                       result["context_epoch"])
            except ValueError:
                raise ControlError() from None
        return result

    def _disclosure_scopes(self, owner, runtime, operation, result, context_epoch=None):
        epochs, turns = set(), []
        if operation in ("open", "status"):
            epochs.add(result["context_epoch"])
            if result["active_turn"]:
                turns.append(result["active_turn"])
        elif operation == "submit":
            turns.append(result)
        else:
            epochs.add(context_epoch)
            turns.extend(result["events"])
        for turn in turns:
            origin = turn["acceptance"]["origin"]
            if operation == "events" and origin["epoch"] != context_epoch:
                raise ControlError()
            epochs.add(origin["epoch"])
        for epoch in epochs:
            try:
                self.scope(owner, runtime["number"], epoch, historical=epoch != runtime["epoch"])
            except Denied:
                raise ControlError("authority_denied", 403) from None
        # Empty batches still disclose a cursor bound to the live epoch's full scope.
        self.scope(owner, runtime["number"], runtime["epoch"])
        return turns

    def recheck_result(self, owner, path, method, data, result):
        """Fence prepared content after an adapter's final wait, without dispatch."""
        if len(path) == 2 and path[1] in ("stop", "cancel"):
            self._own(owner, path[0])
            return result  # Authenticated owner cleanup stays content-free after access loss.
        self.retire_lost_access(owner.subject)
        self.service.require_active(owner.subject)
        if not path or path[-1] == "resume":
            views = result if method == "GET" else [result]
            checked = []
            for view in views:
                session = self._own(owner, view["id"])
                if "epoch" in view and view["epoch"] != session["epoch"]:
                    checked.append(self._cleanup_view(session))
                else:
                    checked.append(self._fence_view(view, session))
            return checked if method == "GET" else checked[0]
        session = self._own(owner, path[0])
        runtime = self._ready(owner, session)
        operation = "open" if path[1] == "conversation" else path[1]
        context_epoch = (self.state.workspace_conversation(data["conversation"], runtime["number"], session["id"])
                         if operation == "events" else None)
        self._disclosure_scopes(owner, runtime, operation, result, context_epoch)
        return result

    async def dispatch(self, owner, path, method, data):
        """Shared public browser/REST adapter; selectors and identity stay server-derived."""
        if not path and method == "GET":
            return await self.list(owner)
        if not path and method == "POST" and set(data) == {"wiki"}:
            return await self.open(owner, data["wiki"])
        if method != "POST" or len(path) != 2:
            raise ContentError("No such workspace operation.")
        identifier, operation = path
        if operation in ("stop", "resume") and not data:
            return await getattr(self, operation)(owner, identifier)
        fields = {"conversation": {"request_id", "new_conversation"},
                  "status": {"request_id", "conversation"},
                  "submit": {"request_id", "conversation", "prompt"},
                  "events": {"request_id", "conversation", "after"},
                  "cancel": {"request_id", "conversation", "turn"}}
        if operation not in fields or set(data) != fields[operation]:
            raise ContentError("Provide only the fields required for this conversation operation.")
        if operation == "cancel":
            return await self.cancel(owner, identifier, **data)
        return await self.conversation(owner, identifier, "open" if operation == "conversation" else operation, **data)

    def _publishing(self, identifier, minimum="write"):
        session = self.state.workspace_session(identifier)
        if not session or session["state"] != "active" or not session["mode"]:
            return False
        runtime = self.state.workspace_runtime_number(session["runtime"])
        try:
            self.scope(self.owner_record(session), session["runtime"], runtime["epoch"])
            state = self.views.view_state(session["runtime"], session["wiki"])
            return (not self._reset_pending(session["runtime"]) and runtime["state"] == "running"
                    and self.decide(session["subject"], session["wiki"]) == session["mode"]
                    and self.service._still_allowed(session["subject"], session["wiki"], minimum=minimum)
                    and state and state.get("hosted_epoch") == runtime["epoch"]
                    and (state["mode"] == "write" if minimum == "write" else state["mode"] != "read")
                    and self._fresh(runtime["number"]))
        except (Denied, DriveError):
            return False

    def publication_scope(self, buffer, slug):
        session = self.state.workspace_session(buffer.client.removeprefix("workspace:"))
        if not session or not self._publishing(session["id"]):
            raise Denied(REFUSED)
        runtime = self.state.workspace_runtime_number(session["runtime"])
        return self.scope(self.owner_record(session), session["runtime"], runtime["epoch"])["wikis"]

    async def edit_cycle(self, force=False):
        if not self.enabled:
            return []
        results = []
        for session in self.state.workspace_sessions(state="active"):
            if not self._publishing(session["id"], "contribute"):
                continue
            buffer = EditBuffer(self.views, session["runtime"], session["subject"], kind="workspace-edit",
                                title="Edit wiki pages from a hosted workspace", origin="a hosted workspace",
                                client=f"workspace:{session['id']}")
            step = partial(self.service._drive_step, self.views, session["runtime"], session["subject"])
            slug = session["wiki"]
            await step(slug, "Drop scan", self.service.drive_drop_cycle, buffer, slug,
                       fence=partial(self._publishing, session["id"], "contribute"))
            result = (await step(slug, "Edit publication", self.service.publish_edits, buffer, slug, force,
                                 fence=partial(self._publishing, session["id"]))
                      if session["mode"] == "write" else None)
            await step(None, "Status page write", self.service._write_drive_status,
                       self.views, session["runtime"], session["subject"])
            if result:
                results.append(result)
        return results

    async def reconcile(self):
        if not self.enabled:
            return
        await self._repair_accounts()
        for runtime in self.state.workspace_runtimes():
            number = runtime["number"]
            try:
                rows = self.state.workspace_sessions(runtime=number)
                if any(row["mode"] and (row["state"] != "active"
                       or self._decision(row["subject"], row["wiki"]) != row["mode"]) for row in rows):
                    async with self.lock:
                        await self._stage(number, {row["id"]: self._decision(row["subject"], row["wiki"])
                                                  if row["state"] == "active" else None for row in rows})
                if self._reset_pending(number):
                    await self._reset(number)
                else:
                    for session in self.state.workspace_sessions(runtime=number, state="active"):
                        if session["mode"]:
                            async with (self.service.access_lock(session["wiki"]),
                                        self.service.drive_lock(session["wiki"])):
                                current = self.state.workspace_runtime_number(number)
                                if current["state"] == "running" and not self._reset_pending(number):
                                    await self._materialize(current, session, session["mode"])
                    current = self.state.workspace_runtime_number(number)
                    if current["state"] == "running" and (current["issued_at"] or 0) + RENEW_SECONDS <= self.now():
                        async with self.lock:
                            if self._fresh(number):
                                await self._write_desired(self.state.workspace_runtime_number(number), True)
                # Recreate a missing stopped authority after a partial filesystem delivery.
                current = self.state.workspace_runtime_number(number)
                if current["state"] == "stopped":
                    document = read_document(self.runtime_dir / "desired" / f"wr{number}.json")
                    retiring = sorted(row["epoch"] for row in self.state.workspace_accounts(number)
                                      if row["retired"] and not row["closed"])
                    if (not document or document.get("generation") != current["generation"]
                            or document.get("retiring_epochs") != retiring):
                        await self._write_desired(current, False)
                for session in self.state.workspace_sessions(runtime=number, state="stopped"):
                    if not self._closing_reasons(session, self.now(), self.views.observed()):
                        self.state.set_workspace_session(session["id"], state="closed", closed=stamp())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Hosted reconciliation remains pending (%s)", type(exc).__name__)

    async def _repair_accounts(self):
        """Converge committed retirement and interrupted secret delivery before reset."""
        async with self.lock:
            try:
                for account in self.state.workspace_accounts():
                    if account["retired"]:
                        await self.service._thread(self._discard_account, account["number"])
                if any(row["retired"] and row["retired_generation"] is None
                       for row in self.state.workspace_accounts()):
                    await self._publish_accounts()
                observed = self.views.observed()
                for runtime in self.state.workspace_runtimes():
                    account = runtime["account"]
                    if runtime["state"] != "running" or account is None:
                        continue
                    seen = (observed or {}).get("sessions", {}).get(session_account(account), {})
                    missing = not (self.runtime_dir / "mount-secrets" / session_account(account)).is_file()
                    missing = missing or (observed and observed["agent"] and observed["age"] <= FRESH_SECONDS
                                          and observed["generation"] >= self.state.drive_generation()
                                          and not seen.get("password")
                                          and not self.views.secret_pending(account, session_account))
                    if missing:
                        # Never regenerate a password inside an already exposed epoch.
                        await self._stage(runtime["number"], {}, rotate=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Hosted account recovery remains pending (%s)", type(exc).__name__)

    async def loop(self):
        while not self.service.closing:
            await self.reconcile()
            await asyncio.sleep(RECONCILE_SECONDS)
