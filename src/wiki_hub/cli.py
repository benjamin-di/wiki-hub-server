"""Small HTTP CLI and native-folder Git copies for wiki-hub."""

from __future__ import annotations

import argparse
import asyncio
import base64
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import __version__
from .copy_lock import CopyBusyError, FileLockTimeoutError, copy_lock, file_lock
from .drive_client import DriveClientError
from .drive_ignore import ignored_name
from .extraction_bundle import MAX_SOURCE_PARTS, source_name
from .gitstore import LFS_POINTER, is_lfs_pointer
from .references import manifest_sources

API_PATH = re.compile(r"/api(?:/[A-Za-z0-9][A-Za-z0-9_.:-]*)+")

WINDOWS = os.name == "nt"
PROTECTED_PATHS = (":(top,icase,literal)raw", ":(top,icase,literal)reference")
EDITABLE_PATHS = (":(top,exclude,icase,literal)raw", ":(top,exclude,icase,literal)reference")
DROP_QUIET_SECONDS = 20
JOB_EXIT = {"completed": 0, "succeeded": 0, "failed": 1, "interrupted": 1, "cancelled": 1, "uncertain": 3}


class CLIError(Exception):
    """An error safe to display without credentials or a traceback."""


class APIResponseError(CLIError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def config_directory() -> Path:
    if os.environ.get("WIKI_CONFIG_DIR"):
        return Path(os.environ["WIKI_CONFIG_DIR"]).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "wiki-hub"
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "wiki-hub"


class CredentialStore:
    """Prefer the OS keyring; headless Unix falls back to an owner-only file."""

    def __init__(self, directory: Path | None = None, *, lock_timeout: float = 75):
        self.directory = directory or config_directory()
        self.path = self.directory / "config.json"
        self.lock_timeout = lock_timeout
        self._mutex = threading.RLock()
        self._lock_depth = 0
        self.keyring = None
        try:
            import keyring

            if keyring.get_keyring().priority > 0:
                self.keyring = keyring
        except (ImportError, RuntimeError):
            pass

    @contextmanager
    def locked(self):
        """Serialize credential reads, provider refresh and publication together."""
        message = "Another sign-in operation is using this configuration. Retry after it finishes."
        deadline = time.monotonic() + self.lock_timeout
        if not self._mutex.acquire(timeout=self.lock_timeout):
            raise CLIError(message)
        try:
            if self._lock_depth:
                yield
                return
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                with file_lock(self.directory / "credentials.lock", timeout=max(0, deadline - time.monotonic())):
                    self._lock_depth = 1
                    try:
                        yield
                    finally:
                        self._lock_depth = 0
            except FileLockTimeoutError as exc:
                raise CLIError(message) from exc
        finally:
            self._mutex.release()

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        if os.name != "nt" and stat.S_IMODE(self.path.stat().st_mode) & 0o077:
            raise CLIError(f"Make {self.path} readable only by its owner before continuing.")
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise CLIError(f"Cannot read settings at {self.path}.") from exc

    def _write(self, data: dict[str, Any]) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="config-", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream)
                stream.write("\n")
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def server(self) -> str | None:
        with self.locked():
            return self._read().get("server")

    def set_server(self, server: str) -> None:
        with self.locked():
            data = self._read()
            data["server"] = server
            self._write(data)

    def agent(self) -> str | None:
        with self.locked():
            return self._read().get("agent")

    def set_agent(self, identifier: str) -> None:
        with self.locked():
            data = self._read()
            data["agent"] = identifier
            self._write(data)

    @staticmethod
    def _chunk_services(name: str, record: dict[str, Any]) -> list[str]:
        if record.get("_wiki_hub_keyring") != 1:
            return []
        generation, count = record.get("generation"), record.get("count")
        if (
            not isinstance(generation, str) or len(generation) != 32
            or any(c not in "0123456789abcdef" for c in generation)
            or type(count) is not int or not 1 <= count <= 128
        ):
            raise ValueError("Invalid credential index")
        prefix = "wiki-hub/chunks/" + hashlib.sha256(name.encode()).hexdigest() + "/" + generation
        return [f"{prefix}/{index}" for index in range(count)]

    def _delete_chunks(self, services: list[str]) -> None:
        for service in services:
            try:
                self.keyring.delete_password(service, "credential")
            except Exception:
                pass

    def _put_keyring(self, name: str, value: dict[str, Any]) -> None:
        previous = self.keyring.get_password("wiki-hub", name)
        try:
            old_chunks = self._chunk_services(name, json.loads(previous)) if previous else []
        except (ValueError, TypeError, AttributeError):
            old_chunks = []
        payload = json.dumps(value, separators=(",", ":"))
        new_chunks = []
        try:
            # WinVault stores UTF-16 and limits each blob to 2560 bytes. JSON is
            # ASCII escaped, so 1000 characters fit even for Unicode values.
            if WINDOWS and len(payload) > 1000:
                chunks = [payload[i:i + 1000] for i in range(0, len(payload), 1000)]
                record = {"_wiki_hub_keyring": 1, "generation": uuid.uuid4().hex, "count": len(chunks)}
                new_chunks = self._chunk_services(name, record)
                for service, chunk in zip(new_chunks, chunks, strict=True):
                    self.keyring.set_password(service, "credential", chunk)
                payload = json.dumps(record)
            # Publish the new index only after every chunk has been saved.
            self.keyring.set_password("wiki-hub", name, payload)
        except Exception:
            self._delete_chunks(new_chunks)
            raise
        self._delete_chunks(old_chunks)

    def get(self, name: str) -> dict[str, Any] | None:
        with self.locked():
            return self._get(name)

    def _get(self, name: str) -> dict[str, Any] | None:
        if self.keyring:
            try:
                value = self.keyring.get_password("wiki-hub", name)
                if value:
                    record = json.loads(value)
                    services = self._chunk_services(name, record)
                    if services:
                        record = json.loads("".join(self.keyring.get_password(s, "credential") for s in services))
                    return record
            except Exception:
                # A locked desktop keyring should not hide an existing headless record.
                pass
        return self._read().get("credentials", {}).get(name)

    def put(self, name: str, value: dict[str, Any]) -> None:
        with self.locked():
            self._put(name, value)

    def _put(self, name: str, value: dict[str, Any]) -> None:
        failure = " No credential-manager backend is available."
        if self.keyring:
            try:
                self._put_keyring(name, value)
            except Exception as exc:
                # Native exception messages may contain secrets. Report only a
                # numeric Windows error, when present, without guessing its cause.
                code = getattr(exc, "winerror", None)
                failure = f" Windows error {code}." if type(code) is int else ""
            else:
                data = self._read()
                data.get("credentials", {}).pop(name, None)
                self._write(data)
                return
        if WINDOWS:
            raise CLIError("Windows Credential Manager could not save credentials." + failure + " Retry wiki login.")
        data = self._read()
        data.setdefault("credentials", {})[name] = value
        self._write(data)


def oauth_key(server: str) -> str:
    return "oauth:" + server.rstrip("/")


def agent_key(server: str, identifier: str) -> str:
    return "agent:" + server.rstrip("/") + ":" + identifier


def repo_key(directory: Path) -> str:
    normalized = os.path.normcase(str(directory.resolve()))
    return "git:" + hashlib.sha256(normalized.encode()).hexdigest()


class APIClient:
    def __init__(self, server: str, store: CredentialStore, http: httpx.Client | None = None):
        self.server = server.rstrip("/")
        self.store = store
        self.agent_id = store.agent()
        self.http = http or httpx.Client(timeout=60, follow_redirects=False)

    def public_config(self) -> dict[str, Any]:
        response = self.http.get(self.server + "/api/config")
        self._check(response)
        return response.json()

    @staticmethod
    def _check(response: httpx.Response) -> None:
        if not response.is_success:
            # The server's own error text explains denials and suggests corrections; never echo other bodies.
            try:
                try:
                    content = response.content
                except httpx.ResponseNotRead:
                    # Downloads leave the response unread. Inspect only a small
                    # error body; an HTML error page must not consume unlimited RAM.
                    content = next(response.iter_bytes(chunk_size=8193), b"")
                detail = json.loads(content).get("error") if content and len(content) <= 8192 else None
            except (ValueError, AttributeError):
                detail = None
            suffix = f": {detail}" if isinstance(detail, str) and len(detail) <= 1000 else "."
            raise APIResponseError(response.status_code, f"Request failed (HTTP {response.status_code}){suffix}")

    def _refresh(self, token: dict[str, Any]) -> dict[str, Any]:
        if not token.get("refresh_token"):
            raise CLIError("Your sign-in has expired. Run wiki login again.")
        response = self.http.post(
            token["token_endpoint"],
            data={
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "client_id": token["client_id"],
                "resource": token["resource"],
            },
        )
        self._check(response)
        updated = response.json()
        if "access_token" not in updated:
            raise CLIError("Sign-in could not be refreshed. Run wiki login again.")
        token.update(updated)
        token["expires_at"] = time.time() + float(updated.get("expires_in", 300))
        self.store.put(oauth_key(self.server), token)
        return token

    def _token(self, key: str, failed: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.store.locked():
            token = self.store.get(key)
            if not token:
                raise CLIError("Run wiki login first.")
            # Reload after a rejected request: another caller may have refreshed,
            # signed in again or cleared the credential while HTTP was in flight.
            refresh = failed is not None and token == failed
            expired = token.get("expires_at", 0) <= time.time() + 30
            if not self.agent_id and (expired or refresh):
                token = self._refresh(token)
            return token

    def _response(self, method: str, path: str, *, stream: bool = False, **kwargs: Any) -> httpx.Response:
        # Names reach the path from arguments, including model-driven MCP tool calls; refuse any
        # that could become another endpoint through "..", "?", "#" or "/".
        if not API_PATH.fullmatch(path):
            raise CLIError("Choose a valid wiki, job or item name.")
        key = agent_key(self.server, self.agent_id) if self.agent_id else oauth_key(self.server)
        token = self._token(key)
        def send():
            request = self.http.build_request(
                method, self.server + path, headers={"Authorization": "Bearer " + token["access_token"]}, **kwargs
            )
            return self.http.send(request, stream=stream)

        response = send()
        if response.status_code == 401 and token.get("refresh_token"):
            response.close()
            token = self._token(key, failed=token)
            response = send()
        try:
            self._check(response)
        except BaseException:
            response.close()
            raise
        return response

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._response(method, path, **kwargs)
        try:
            return response.json() if response.content else None
        finally:
            response.close()

    def conversation_request(self, session, operation, data):
        """Persist retry identity before sending; never retry a lost acceptance response."""
        if not re.fullmatch(r"[0-9a-f]{16}", session):
            raise CLIError("Use the hosted session ID from session list.")
        identifier = data.get("request_id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
            raise CLIError("Preserve a 32-hex --request-id for this operation.")
        record = {"server": self.server, "session": session, "request_id": identifier, "operation": operation,
                  "fingerprint": hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                                          separators=(",", ":")).encode()).hexdigest()}
        key = hashlib.sha256(json.dumps([self.server, session, identifier]).encode()).hexdigest()
        with self.store.locked():
            directory = self.store.directory / "conversations"
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = directory / (key + ".json")
            if path.exists() or path.is_symlink():
                if path.is_symlink() or json.loads(path.read_text()) != record:
                    raise CLIError("Request ID has different saved input; inspect status before another submission.")
            else:
                self._save_submission(path, record)
        response = self._response("POST", f"/api/workspace-sessions/{session}/{operation}", json=data, stream=True)
        try:
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw.extend(chunk)
                if len(raw) > 512 * 1024:
                    raise CLIError("Conversation reply exceeded its bound; inspect status without replaying.")
            return json.loads(raw)
        finally:
            response.close()

    def submit(self, wiki: str, filename: str, content_base64: str, instructions: str = "",
               submission_id: str | None = None, *, folder: str | None = None,
               attachments: list[dict[str, str]] | None = None, bundle_name: str | None = None,
               quiet: bool = False):
        identifier = submission_id if submission_id is not None else uuid.uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", identifier):
            raise CLIError("Use a submission ID of 1–128 letters, digits, dots, colons, dashes or underscores.")
        inputs = [content_base64, instructions]
        if attachments:
            inputs.append(attachments)
        if bundle_name is not None:
            inputs.append({"bundle_name": bundle_name})
        record = {"server": self.server, "wiki": wiki, "submission_id": identifier, "filename": filename,
                  "fingerprint": hashlib.sha256(json.dumps(inputs).encode()).hexdigest()}
        placement = {"mode": "auto"} if folder is None else {"mode": "exact", "folder": folder.removesuffix("/")}
        if folder is not None:
            record["placement"] = placement
        key = hashlib.sha256(json.dumps([self.server, wiki, identifier]).encode()).hexdigest()
        with self.store.locked():
            directory = self.store.directory / "submissions"
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = directory / (key + ".json")
            if path.exists() or path.is_symlink():
                if path.is_symlink() or json.loads(path.read_text()) != record:
                    raise CLIError("Submission ID has different saved input; inspect it first.")
            else:
                self._save_submission(path, record)
        if not quiet:
            print(f"Submission ID: {identifier} (reuse --submission-id after a lost reply)", file=sys.stderr)
        return self.request("POST", f"/api/wikis/{wiki}/submissions", json={
            "filename": filename, "content_base64": content_base64,
            "instructions": instructions, "submission_id": identifier,
            "placement": placement if folder is None else {"mode": "exact", "folder": folder},
            **({"attachments": attachments} if attachments else {}),
            **({"bundle_name": bundle_name} if bundle_name is not None else {}),
        })

    @staticmethod
    def _save_submission(path: Path, record: dict[str, Any]) -> None:
        temporary = None
        try:
            # Publish a complete record, so a failed local write cannot
            # strand this ID before its first request was even sent.
            fd, name = tempfile.mkstemp(prefix=".submission-", suffix=".part", dir=path.parent)
            temporary = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            if WINDOWS:
                os.rename(temporary, path)
            else:
                os.link(temporary, path)
        except FileExistsError:
            if path.is_symlink() or json.loads(path.read_text()) != record:
                raise CLIError("Submission ID has different saved input; inspect it first.") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def download(self, wiki: str, path: str, destination: Path, revision: str | None = None) -> None:
        """Save an original through the authenticated API without replacing a local file."""
        destination = destination.expanduser().absolute()
        if destination.exists() or destination.is_symlink():
            raise CLIError("Choose a new output file; the destination already exists.")
        params = {"path": path}
        if revision is not None:
            params["revision"] = revision
        response = self._response("GET", f"/api/wikis/{wiki}/document", stream=True, params=params)
        temporary = None
        try:
            if revision is not None and response.headers.get("X-Wiki-Revision") != revision:
                raise CLIError("The server did not confirm the requested revision. No original was saved.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(prefix=".wiki-download-", suffix=".part", dir=destination.parent)
            temporary = Path(name)
            with os.fdopen(descriptor, "wb") as output:
                for chunk in response.iter_bytes():
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            try:
                # Windows rename refuses an existing destination. On POSIX,
                # hard-link the completed file to obtain the same no-replace
                # guarantee; rename there would overwrite a concurrent save.
                if WINDOWS:
                    os.rename(temporary, destination)
                else:
                    os.link(temporary, destination)
            except FileExistsError:
                raise CLIError("Choose a new output file; the destination already exists.") from None
        finally:
            try:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            finally:
                response.close()
        print(f"Original document saved: {destination}")

    def login(self, open_browser: bool = True, timeout: int = 600) -> None:
        config = self.public_config()
        discovery = self.http.get(config["issuer"].rstrip("/") + "/.well-known/openid-configuration")
        self._check(discovery)
        endpoints = discovery.json()
        response = self.http.post(
            endpoints["device_authorization_endpoint"],
            data={
                "client_id": config["client_id"],
                "scope": config.get("scope", "openid offline_access"),
                "resource": config["resource"],
            },
        )
        self._check(response)
        device = response.json()
        print("Open " + device["verification_uri"])
        print("Code: " + device["user_code"])
        if open_browser:
            try:
                webbrowser.open(device.get("verification_uri_complete", device["verification_uri"]))
            except webbrowser.Error:
                pass
        deadline = time.monotonic() + min(timeout, float(device.get("expires_in", timeout)))
        interval = max(1, float(device.get("interval", 5)))
        while time.monotonic() < deadline:
            time.sleep(interval)
            response = self.http.post(
                endpoints["token_endpoint"],
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": device["device_code"],
                    "client_id": config["client_id"],
                    "resource": config["resource"],
                },
            )
            payload = response.json()
            if response.is_success and payload.get("access_token"):
                payload.update(
                    token_endpoint=endpoints["token_endpoint"],
                    client_id=config["client_id"],
                    resource=config["resource"],
                    expires_at=time.time() + float(payload.get("expires_in", 300)),
                )
                with self.store.locked():
                    self.store.put(oauth_key(self.server), payload)
                    self.store.set_server(self.server)
                print("Signed in.")
                return
            error = payload.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            if error in {"access_denied", "expired_token"}:
                raise CLIError("Sign-in was declined or expired. Run wiki login to retry.")
            raise CLIError("The identity provider could not complete sign-in.")
        raise CLIError("Sign-in timed out. Run wiki login to retry.")


class HTTPService:
    """The same MCP tools can use the authenticated API from a local CLI."""

    def __init__(self, client: APIClient):
        self.client = client

    async def list_wikis(self, subject: str, *, include_descriptions: bool = True):
        params = None if include_descriptions else {"include_descriptions": "false"}
        return self.client.request("GET", "/api/wikis", params=params)

    async def pages(self, subject: str, wiki: str):
        return self.client.request("GET", f"/api/wikis/{wiki}/pages")

    async def read_page(self, subject: str, wiki: str, path: str, revision: str | None = None,
                        start_line: int | None = None, end_line: int | None = None):
        params = {"path": path}
        if revision is not None:
            params["revision"] = revision
        for name, value in (("start_line", start_line), ("end_line", end_line)):
            if value is not None:
                params[name] = str(value)
        result = self.client.request("GET", f"/api/wikis/{wiki}/page", params=params)
        if revision is not None and (not isinstance(result, dict) or result.get("revision") != revision):
            raise CLIError("The server did not confirm the requested revision. No pinned read was returned.")
        if (start_line is not None or end_line is not None) and (
                not isinstance(result, dict) or "total_lines" not in result):
            raise CLIError("This server does not support line-range reads. Upgrade it or read the whole page.")
        return result

    async def search(self, subject: str, wiki: str | None, query: str, limit: int = 10):
        if wiki is not None:
            return self.client.request("GET", f"/api/wikis/{wiki}/search", params={"q": query, "limit": limit})
        try:
            return self.client.request("GET", "/api/search", params={"q": query, "limit": limit})
        except CLIError as exc:
            if "HTTP 404" in str(exc):
                raise CLIError("This server cannot search all wikis at once. Name a wiki or upgrade it.") from None
            raise

    async def extract_preview(self, subject: str, wiki: str, filename: str, content_base64: str):
        return self.client.request("POST", f"/api/wikis/{wiki}/extract",
                                   json={"filename": filename, "content_base64": content_base64})

    async def ingest(self, subject: str, wiki: str, filename: str, content_base64: str, instructions: str = "",
                     submission_id: str | None = None, *, folder: str | None = None):
        return self.client.submit(wiki, filename, content_base64, instructions, submission_id, folder=folder)

    async def upload_link(self, subject: str, wiki: str, filename: str, instructions: str = "",
                          submission_id: str | None = None, *, folder: str | None = None):
        return self.client.request("POST", f"/api/wikis/{wiki}/upload-links",
                                   json={"filename": filename, "instructions": instructions,
                                         "submission_id": submission_id,
                                         **({"folder": folder} if folder is not None else {})})

    async def maintain(self, subject: str, wiki: str, instructions: str, submission_id: str,
                       backfill_references: bool = False):
        return self.client.request("POST", f"/api/wikis/{wiki}/maintenance",
                                   json={"instructions": instructions, "submission_id": submission_id,
                                         **({"backfill_references": True} if backfill_references else {})})

    async def refile(self, subject: str, wiki: str, source: str, destination: str):
        return self.client.request("POST", f"/api/wikis/{wiki}/refile",
                                   json={"source": source, "destination": destination})

    async def jobs(self, subject: str, wiki: str, status=None, limit=50, before=None):
        params = {"limit": str(limit)}
        if status is not None:
            params["status"] = status
        if before is not None:
            params["before"] = before
        return self.client.request("GET", f"/api/wikis/{wiki}/jobs", params=params)

    async def job(self, subject: str, jobid: str):
        return self.client.request("GET", f"/api/jobs/{jobid}")

    async def undo_ingest(self, subject: str, job_id: str):
        return self.client.request("POST", f"/api/jobs/{job_id}/undo")

    async def history(self, subject: str, wiki: str):
        return self.client.request("GET", f"/api/wikis/{wiki}/history")

    @property
    def workspaces(self):
        return HTTPWorkspaces(self.client)


class HTTPWorkspaces:
    def __init__(self, client: APIClient):
        self.client = client

    @staticmethod
    def owner(subject: str, access=None, *, cleanup=False):
        return subject

    async def open(self, owner, wiki: str):
        return self.client.request("POST", "/api/workspace-sessions", json={"wiki": wiki})

    async def list(self, owner):
        return self.client.request("GET", "/api/workspace-sessions")

    async def stop(self, owner, session: str):
        return self.client.request("POST", f"/api/workspace-sessions/{session}/stop")

    async def resume(self, owner, session: str):
        return self.client.request("POST", f"/api/workspace-sessions/{session}/resume")

    async def conversation(self, owner, session, operation, request_id, **data):
        return self.client.conversation_request(session, "conversation" if operation == "open" else operation,
                                                {"request_id": request_id, **data})

    async def cancel(self, owner, session, request_id, conversation, turn):
        return self.client.conversation_request(session, "cancel", {"request_id": request_id,
                                                                    "conversation": conversation, "turn": turn})


def session_command(client: APIClient, args: argparse.Namespace) -> Any:
    if args.session_command == "open":
        return client.request("POST", "/api/workspace-sessions", json={"wiki": args.wiki})
    if args.session_command == "list":
        return client.request("GET", "/api/workspace-sessions")
    if args.session_command in ("stop", "resume"):
        return client.request("POST", f"/api/workspace-sessions/{args.id}/{args.session_command}")
    data = {"request_id": args.request_id}
    if args.session_command == "conversation":
        data["new_conversation"] = args.new
    else:
        data["conversation"] = args.conversation
    if args.session_command == "submit":
        data["prompt"] = args.prompt
    elif args.session_command == "events":
        data["after"] = args.after
    elif args.session_command == "cancel":
        data["turn"] = args.turn
    return client.conversation_request(args.id, args.session_command, data)


def git_run(
    arguments: list[str], directory: Path, credentials: dict[str, Any] | None = None, check: bool = True,
    *, input_data: str | bytes | None = None, binary: bool = False, index: Path | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Supply a repository token through askpass, never a command argument or remote URL."""
    environment = os.environ.copy()
    environment.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never", LC_ALL="C")
    with tempfile.TemporaryDirectory(prefix="wiki-git-") as temporary:
        if credentials:
            helper = Path(temporary) / "askpass.py"
            helper.write_text(
                "from wiki_hub.git_auth import main\nraise SystemExit(main())\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                launcher = Path(temporary) / "askpass.cmd"
                launcher.write_text(f'@"{sys.executable}" "{helper}" %*\r\n', encoding="utf-8")
            else:
                launcher = Path(temporary) / "askpass"
                launcher.write_text(
                    "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " " + shlex.quote(str(helper)) + ' "$@"\n',
                    encoding="utf-8",
                )
                launcher.chmod(0o700)
            environment.update(
                GIT_ASKPASS=str(launcher),
                WIKI_GIT_USERNAME=credentials["username"],
                WIKI_GIT_TOKEN=credentials["token"],
                WIKI_GIT_ALLOWED_URLS=json.dumps([credentials["url"]]),
            )
        environment["GIT_LFS_SKIP_SMUDGE"] = "1"
        if index is not None:
            environment["GIT_INDEX_FILE"] = str(index)
        try:
            result = subprocess.run(
                ["git", "-c", "credential.helper=", "-c", "http.lowSpeedLimit=1000",
                 "-c", "http.lowSpeedTime=30", *arguments],
                cwd=directory,
                env=environment,
                text=not binary,
                encoding=None if binary else "utf-8",
                errors=None if binary else "replace",
                input=input_data,
                capture_output=True,
                timeout=600,
            )
        except subprocess.TimeoutExpired as exc:
            raise CLIError("Git timed out. Local work was preserved; inspect the remote before retrying.") from exc
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        if credentials:
            detail = detail.replace(credentials["token"], "[credential]")
        raise CLIError("Git stopped: " + detail)
    return result


def clone(
    client: APIClient,
    wiki: str,
    directory: Path,
    *,
    read_only: bool = False,
    requested_write: bool | None = None,
    quiet: bool = False,
) -> None:
    is_agent = bool(getattr(client, "agent_id", None))
    read_only = read_only or is_agent
    target = directory.expanduser().resolve()
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise CLIError("Choose an empty directory for the local copy.")
    target.parent.mkdir(parents=True, exist_ok=True)
    git_run(["lfs", "version"], target.parent)
    credentials = client.request("POST", f"/api/wikis/{wiki}/clone", json={"write": not read_only})
    canonical = credentials.get("wiki")
    if not isinstance(canonical, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", canonical):
        raise CLIError("The server did not return a canonical wiki identity. Upgrade the server before cloning.")
    credentials["requested_write"] = (
        False if is_agent else (not read_only if requested_write is None else requested_write)
    )
    parsed = urlsplit(credentials["url"])
    if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
        raise CLIError("The server returned an invalid Git URL.")
    git_run(["clone", credentials["url"], str(target)], target.parent, credentials)
    git_run(["lfs", "install", "--local", "--skip-smudge"], target)
    client.store.put(repo_key(target), credentials)
    git_run(["config", "wikihub.server", client.server], target)
    git_run(["config", "wikihub.wiki", canonical], target)
    if not quiet:
        print(f"Local copy ready: {target}")


def copy_metadata(directory: Path) -> tuple[str, str]:
    server = git_run(["config", "--local", "--get", "wikihub.server"], directory, check=False).stdout.strip()
    wiki = git_run(["config", "--local", "--get", "wikihub.wiki"], directory, check=False).stdout.strip()
    parsed = urlsplit(server)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", wiki)):
        raise CLIError("This copy has incomplete Wiki Hub metadata. Repair it or create a new wiki clone.")
    return server.rstrip("/"), wiki


def sync(directory: Path, store: CredentialStore, *, quiet: bool = False, refresh_credential: bool = False,
         quiet_seconds: int | None = None, report: dict | None = None) -> str:
    directory = directory.expanduser().resolve()
    root = Path(git_run(["rev-parse", "--show-toplevel"], directory).stdout.strip())
    lock_path = Path(git_run(["rev-parse", "--git-path", "wiki-hub-sync.lock"], root).stdout.strip())
    if not lock_path.is_absolute():
        lock_path = root / lock_path
    if report is None:
        report = {}
    report.update(submissions=[], skipped=[], warnings=[])
    try:
        with copy_lock(lock_path):
            if quiet_seconds is None:
                configured = git_run(["config", "--local", "--int", "--get", "wikihub.quietSeconds"],
                                     root, check=False)
                if configured.returncode not in {0, 1}:
                    raise CLIError("Set wikihub.quietSeconds to a nonnegative integer.")
                quiet_seconds = int(configured.stdout) if configured.returncode == 0 else DROP_QUIET_SECONDS
            if quiet_seconds < 0:
                raise CLIError("Set --quiet or wikihub.quietSeconds to a nonnegative number of seconds.")
            return _sync_copy(root, store, quiet=quiet, refresh_credential=refresh_credential,
                              report=report, quiet_seconds=quiet_seconds)
    except CopyBusyError as exc:
        raise CLIError(str(exc)) from exc
    finally:
        if not quiet:
            _print_sync_report(report)


def _check_merge_policy(root: Path) -> None:
    # A strategy override alone does not neutralize low-level custom drivers.
    drivers = git_run(["config", "--name-only", "--get-regexp", r"^merge\..*\.driver$"], root, check=False)
    if drivers.returncode == 0:
        raise CLIError("Custom merge drivers are unsupported. "
                       "Remove this policy or manage the copy with Git explicitly.")
    if drivers.returncode != 1:
        raise CLIError("Git could not inspect the merge policy. Local work was preserved.")
    paths = git_run(["ls-files", "-z"], root, binary=True).stdout
    attributes = git_run(["check-attr", "-z", "merge", "--stdin"], root,
                         input_data=paths, binary=True).stdout
    fields = attributes.split(b"\0")[:-1] if attributes.endswith(b"\0") else []
    if (len(fields) != 3 * len(paths.split(b"\0")[:-1])
            or (attributes and (not attributes.endswith(b"\0") or len(fields) % 3))
            or any(value not in {b"unspecified", b"set", b"unset", b"text", b"binary", b"lfs"}
                   for value in fields[2::3])):
        raise CLIError("Unsupported custom or union merge attribute. "
                       "Remove this policy or use an explicit Git workflow.")


def _verify_merge_complete(root: Path) -> None:
    if (git_run(["ls-files", "-u"], root).stdout.strip()
            or git_run(["rev-parse", "--verify", "MERGE_HEAD"], root, check=False).returncode == 0):
        raise CLIError("Git left an incomplete merge. Resolve it explicitly; no sync success was reported.")


def _git_paths(root: Path, *arguments: str) -> set[str]:
    command, *options = arguments
    result = git_run([command, "-z", *options], root, binary=True)
    return {path.decode("utf-8", errors="surrogateescape") for path in result.stdout.split(b"\0") if path}


def _protect_evidence(root: Path, *, staged_raw: set[str] | None = None) -> None:
    blocked = _git_paths(root, "diff", "--cached", "--name-only", "--no-renames", "--", *PROTECTED_PATHS)
    if staged_raw is not None:
        blocked -= staged_raw
        changed = _git_paths(root, "diff", "--name-only", "--no-renames", "--", *PROTECTED_PATHS)
        blocked |= changed - staged_raw
        fork = git_run(["merge-base", "HEAD", "@{upstream}"], root).stdout.strip()
        blocked |= _git_paths(root, "diff", "--name-only", "--no-renames", fork, "HEAD", "--", *PROTECTED_PATHS)
        blocked |= _git_paths(root, "log", "--format=", "--name-only", "--no-renames", "--no-merges",
                              "@{upstream}..HEAD", "--", *PROTECTED_PATHS)
    if blocked:
        names = ", ".join(repr(path) for path in sorted(blocked))
        raise CLIError(f"Managed sync cannot commit or push changes to accepted raw/ or reference/ paths: {names}. "
                       "Restore the protected paths before syncing. Use wiki refile to move accepted originals.")


def _raw_candidates(root: Path, skipped: list[dict]) -> set[str]:
    raw = PROTECTED_PATHS[0]
    untracked = _git_paths(root, "ls-files", "--others", "--", raw)
    if not untracked:
        return set()
    staged_removals = _git_paths(root, "diff", "--cached", "--name-only", "--no-renames", "--diff-filter=D",
                                 "--", raw)
    ignored = _git_paths(root, "ls-files", "--others", "--ignored", "--exclude-standard", "--", raw)
    candidates = set()
    for path in sorted(untracked - staged_removals):
        parts = path.split("/")
        if parts[0] != "raw":
            reason = "Use lowercase raw/ for intake."
        elif len(parts) == 1:
            reason = "Intake requires files inside raw/."
        elif path in ignored:
            reason = "Excluded by Git ignore rules."
        elif ignored_name(parts[-1]) or any(ignored_name(part, directory=True) for part in parts[1:-1]):
            reason = "Ignored temporary or system name."
        else:
            candidates.add(path)
            continue
        skipped.append({"path": path, "reason": reason})
    return candidates


def _path_bytes(path: str) -> bytes:
    return path.encode("utf-8", errors="surrogateescape")


def _path_list(paths: set[str]) -> bytes:
    return b"".join(_path_bytes(path) + b"\0" for path in sorted(paths))


def _raw_path(root: Path, path: str) -> Path:
    relative = PurePosixPath(path)
    if (relative.as_posix() != path or relative.parts[:1] != ("raw",) or len(relative.parts) < 2
            or ".." in relative.parts or "\\" in path or ":" in path):
        raise CLIError(f"Invalid raw/ intake path: {path!r}.")
    local = root
    for part in relative.parts:
        local /= part
        if local.is_symlink() or local.is_junction():
            raise CLIError(f"Raw/ intake does not follow symlinks or junctions: {path!r}.")
    return local


def _raw_file(root: Path, path: str) -> Path:
    local = _raw_path(root, path)
    if not stat.S_ISREG(local.lstat().st_mode):
        raise CLIError(f"Raw/ intake requires a regular file: {path!r}.")
    return local


def _save_sync_submissions(path: Path, records: dict) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix="wiki-submissions-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(records, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _drop_groups(candidates: set[str], accepted: set[str]) -> dict[str, tuple[str | None, list[str]]]:
    folders = {parent.as_posix() for path in accepted for parent in PurePosixPath(path).parents}
    groups = {}
    for path in sorted(candidates):
        parent = PurePosixPath(path).parent.as_posix()
        placement = parent if parent != "raw" and parent in folders else None
        key = path
        if parent != "raw" and placement is None:
            key = next(folder.as_posix() for folder in reversed(PurePosixPath(path).parents)
                       if folder.as_posix() not in {".", "raw"} and folder.as_posix() not in folders)
            parent = PurePosixPath(key).parent.as_posix()
            placement = parent if parent != "raw" else None
        groups.setdefault(key, (placement, []))[1].append(path)
    return groups


def _stat_fields(info: os.stat_result) -> list[int]:
    return [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino]


def _drop_snapshot(root: Path, key: str, paths: list[str]) -> dict[str, list[int]]:
    snapshot = {path: _stat_fields(_raw_file(root, path).lstat()) for path in paths}
    if key not in snapshot:
        folder = _raw_path(root, key)
        for directory, subdirs, _ in os.walk(folder):
            directory = Path(directory)
            subdirs[:] = [name for name in subdirs if not ignored_name(name, directory=True)
                          and not (directory / name).is_symlink() and not (directory / name).is_junction()]
            snapshot[directory.relative_to(root).as_posix()] = _stat_fields(directory.lstat())
        if key not in snapshot:
            raise FileNotFoundError(key)
    return snapshot


def _check_source_bytes(data: bytes, path: str) -> None:
    if is_lfs_pointer(data):
        raise CLIError(f"{path!r} is a Git LFS pointer. Fetch the original with wiki docs get first.")


def _read_drop(root: Path, key: str, paths: list[str], snapshot: dict[str, list[int]], limit: int,
               *, hash_only: bool = False):
    parts, digests, names = [], {}, set()
    for path in paths:
        local = _raw_file(root, path)
        filename = source_name(local.name)
        if filename.casefold() in names:
            raise CLIError(f"Raw/ bundle files must have distinct filenames: {path!r}.")
        names.add(filename.casefold())
        with local.open("rb") as stream:
            if _stat_fields(os.fstat(stream.fileno())) != snapshot[path]:
                return None
            data = stream.read(limit + 1)
            if len(data) != snapshot[path][0] or _stat_fields(os.fstat(stream.fileno())) != snapshot[path]:
                return None
        limit -= len(data)
        digests[path] = hashlib.sha256(data).hexdigest()
        if not hash_only:
            parts.append((filename, data))
    if snapshot != _drop_snapshot(root, key, paths):
        return None
    if not hash_only:
        for path, (_, data) in zip(paths, parts, strict=True):
            if not data:
                raise CLIError(f"Raw/ source is empty: {path!r}.")
            _check_source_bytes(data, path)
    return digests, [{"filename": name, "content_base64": base64.b64encode(data).decode("ascii")}
                     for name, data in parts]


def _accepted_digests(root: Path, job: dict) -> set[str]:
    job_id = job["id"]
    revision = job.get("revision", "")
    if (not re.fullmatch(r"[a-f0-9]{32}", job_id) or not isinstance(revision, str)
            or not re.fullmatch(r"[a-f0-9]{40,64}", revision)
            or git_run(["merge-base", "--is-ancestor", revision, "@{upstream}"], root, check=False).returncode):
        return set()
    manifest = f"reference/{job_id}.json"
    result = git_run(["cat-file", "blob", f"@{{upstream}}:{manifest}"], root, check=False)
    verified = set()
    for entry in manifest_sources(manifest, result.stdout if result.returncode == 0 else None):
        result = git_run(["cat-file", "blob", f"@{{upstream}}:{entry['path']}"], root, check=False, binary=True)
        if result.returncode == 0:
            pointer = LFS_POINTER.fullmatch(result.stdout)
            digest = pointer[1].decode() if pointer else hashlib.sha256(result.stdout).hexdigest()
            if digest == entry["sha256"]:
                verified.add(digest)
    return verified


def _clean_drop(root: Path, path: str, digest: str) -> bool:
    try:
        local = _raw_file(root, path)
        with local.open("rb") as stream:
            before = os.fstat(stream.fileno())
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        after = local.lstat()
        if (actual == digest and stat.S_ISREG(after.st_mode) and os.path.samestat(before, after)
                and before.st_ctime_ns == after.st_ctime_ns and before.st_mtime_ns == after.st_mtime_ns
                and before.st_size == after.st_size):
            local.unlink()
            return True
    except FileNotFoundError:
        return True
    except CLIError:
        pass
    return False


def _drop_limit_reason(paths: list[str], snapshot: dict[str, list[int]], limit: int) -> str | None:
    if len(paths) > MAX_SOURCE_PARTS:
        return f"A raw/ bundle can contain at most {MAX_SOURCE_PARTS} files."
    if sum(snapshot[path][0] for path in paths) > limit:
        return f"The drop exceeds the upload limit of {limit} bytes."
    return None


def _sync_submissions(root: Path, client: APIClient, wiki: str, candidates: set[str], report: dict,
                      subject: str | None, quiet_seconds: int) -> None:
    ledger = root / git_run(["rev-parse", "--git-path", "wiki-submissions.json"], root).stdout.strip()
    records = json.loads(ledger.read_text(encoding="utf-8")) if subject and ledger.exists() else {}
    observations_key = "_observations"
    previous = records.get(observations_key, {})
    observations = {}
    interval = quiet_seconds * 1_000_000_000
    accepted = _git_paths(root, "ls-tree", "-r", "--name-only", "@{upstream}", "--", "raw/")
    limit = client.public_config().get("upload_limit", 32 * 1024 * 1024)
    groups = _drop_groups(candidates, accepted)
    ready = set()

    def waiting(path):
        report["submissions"].append({"wiki": wiki, "path": path, "submission_id": None, "job": None,
                                      "state": "waiting", "reason": "The drop is still changing or too recent."})

    def read_drop(key, paths, snapshot, *, hash_only=False):
        try:
            return _read_drop(root, key, paths, snapshot, limit, hash_only=hash_only)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return None

    def observe(key, paths, snapshot, digests=None):
        last = previous.get(key)
        # On Windows an in-place write can leave the size and all timestamps unchanged.
        # Compare content only after metadata stops changing, within the upload limit.
        if interval and last and snapshot == last["snapshot"]:
            if digests is None:
                result = read_drop(key, paths, snapshot, hash_only=True)
                digests = result[0] if result is not None else None
        else:
            digests = None
        now = time.time_ns()
        since = last["since"] if digests is not None and digests == last.get("digests") else now
        observations[key] = {"since": since, "snapshot": snapshot, "digests": digests}
        return not interval or (digests is not None and now - since >= interval)

    for key, (_, paths) in groups.items():
        try:
            snapshot = _drop_snapshot(root, key, paths)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            waiting(key)
            continue
        except CLIError as exc:
            if subject:
                raise
            report["skipped"].append({"path": key, "reason": str(exc)})
            continue
        reason = _drop_limit_reason(paths, snapshot, limit)
        if reason or not subject:
            reason = reason or "Raw/ intake requires a person's contribute access. Agents use wiki contribute."
            report["skipped"].extend({"path": path, "reason": reason} for path in paths)
            continue
        if observe(key, paths, snapshot):
            ready.add(key)

    if not subject:
        return
    records[observations_key] = observations
    if observations != previous:
        _save_sync_submissions(ledger, records)

    def handle(submission_id, record, *, parts=None):
        if record["server"] != client.server or record["wiki"] != wiki:
            raise CLIError("A retained raw/ submission belongs to a different Wiki Hub or wiki.")
        if record["subject"] != subject:
            raise CLIError(f"Raw/ submission {record['path']!r} belongs to another sign-in. Local files were kept.")
        key = record["path"]
        row = {"wiki": wiki, "path": key, "submission_id": submission_id, "job": None, "state": "unknown"}
        if parts is None:
            job = client.request("GET", f"/api/wikis/{wiki}/submissions/{submission_id}")["job"]
            if job is None or JOB_EXIT.get(job["status"]) == 1:
                paths = list(record["files"])
                if not set(paths) <= candidates or (key in groups and set(groups[key][1]) != set(paths)):
                    changed = True
                else:
                    try:
                        snapshot = _drop_snapshot(root, key, paths)
                        if _drop_limit_reason(paths, snapshot, limit):
                            return True
                        result = read_drop(key, paths, snapshot)
                    except (FileNotFoundError, NotADirectoryError, PermissionError):
                        result = None
                    if result is None:
                        waiting(key)
                        return True
                    digests, retry_parts = result
                    changed = digests != record["files"]
                if changed:
                    if job is None:
                        records.pop(submission_id)
                    else:
                        record["settled"] = True
                    _save_sync_submissions(ledger, records)
                    return False
                if job is None:
                    if not observe(key, paths, snapshot, digests):
                        _save_sync_submissions(ledger, records)
                        waiting(key)
                        return True
                    _save_sync_submissions(ledger, records)
                    parts = retry_parts
        report["submissions"].append(row)
        if parts is not None:
            job = client.submit(wiki, **parts[0], submission_id=submission_id, folder=record["folder"],
                                attachments=parts[1:], bundle_name=record["bundle_name"], quiet=True)
        row.update(job=job["id"], state=job["status"])
        if record.get("job") != job["id"]:
            record["job"] = job["id"]
            _save_sync_submissions(ledger, records)
        if JOB_EXIT.get(job["status"]) == 1:
            row.update(state="failed", reason=f"Job {job['status']}. Rename or edit the file to resubmit.")
        if JOB_EXIT.get(job["status"]) == 0:
            verified = _accepted_digests(root, job)
            if set(record["files"].values()) <= verified:
                remaining = [path for path, digest in record["files"].items()
                             if path in candidates and not _clean_drop(root, path, digest)]
                report["warnings"].extend({
                    "path": path, "reason": "Kept the local file because it differs from the accepted original. "
                    "Rename it to submit it as a new source.",
                } for path in remaining)
                if not remaining:
                    if record["bundle_name"] is not None:
                        _prune_drop_folders(root, key, record["files"], report["warnings"])
                    record["settled"] = True
                    _save_sync_submissions(ledger, records)
            else:
                report["warnings"].append({
                    "path": key, "reason": "Kept the drop because its accepted bytes could not be verified "
                    "in the fetched tree. Rename it to submit it as a new source.",
                })
        return True

    held = set()
    for submission_id, record in list(records.items()):
        if (submission_id != observations_key and not record.get("settled") and set(record["files"]) & candidates
                and handle(submission_id, record)):
            held.update(record["files"])
    for key, (folder, paths) in groups.items():
        if key not in observations or held.intersection(paths):
            continue
        if key not in ready:
            waiting(key)
            continue
        observation = observations[key]
        result = read_drop(key, paths, observation["snapshot"])
        if result is None or (interval and result[0] != observation["digests"]):
            observations.pop(key)
            _save_sync_submissions(ledger, records)
            waiting(key)
            continue
        digests, parts = result
        content = (digests[key] if key in digests else
                   hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest())
        submission_id = hashlib.sha256(json.dumps([wiki, key, content]).encode()).hexdigest()
        if submission_id in records:
            handle(submission_id, records[submission_id])
            continue
        record = {"server": client.server, "wiki": wiki, "subject": subject, "path": key, "files": digests,
                  "folder": folder, "bundle_name": PurePosixPath(key).name if key not in digests else None}
        records[submission_id] = record
        _save_sync_submissions(ledger, records)
        handle(submission_id, record, parts=parts)


def _prune_drop_folders(root: Path, bundle: str, files: dict[str, str], warnings: list[dict]) -> None:
    folders = {parent.as_posix() for path in files for parent in PurePosixPath(path).parents
               if parent.as_posix() == bundle or parent.as_posix().startswith(bundle + "/")}
    for folder in sorted(folders, key=lambda name: name.count("/"), reverse=True):
        try:
            _raw_path(root, folder).rmdir()
        except CLIError:
            warnings.append({"path": folder, "reason": "Kept the local bundle folder because it changed."})
        except OSError as exc:
            if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
                warnings.append({"path": folder, "reason": "Could not remove the empty local bundle folder."})


def _print_sync_report(report: dict) -> None:
    for row in report.get("submissions", []):
        receipt = ""
        if row["job"]:
            receipt = f" job {row['job']}"
        elif row["submission_id"]:
            receipt = f" submission {row['submission_id']}"
        reason = f" {row['reason']}" if "reason" in row else ""
        print(f"{row['wiki']} {row['path']!r}:{receipt} ({row['state']}){reason}")
    for field, label in (("skipped", "Skipped"), ("warnings", "Warning")):
        for row in report.get(field, []):
            print(f"{label} {row['path']!r}: {row['reason']}", file=sys.stderr)


def wait_for_job(client: APIClient, job: str, timeout: int | None) -> tuple[dict | None, int]:
    deadline = time.monotonic() + timeout if timeout is not None else None
    value = None
    backoff = 1
    while True:
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        options = {"timeout": min(60, max(0.1, remaining))} if remaining is not None else {}
        exit_code = 4
        try:
            observed = client.request("GET", f"/api/jobs/{job}", **options)
            if not isinstance(observed, dict) or not isinstance(observed.get("status"), str):
                raise CLIError("Wiki Hub returned an invalid job status.")
        except httpx.TransportError:
            pass
        except (CLIError, ValueError) as exc:
            if not isinstance(exc, APIResponseError) or not 500 <= exc.status_code < 600:
                print(str(exc), file=sys.stderr)
                return value, exit_code
        else:
            value = observed
            if value["status"] in JOB_EXIT:
                return value, JOB_EXIT[value["status"]]
            exit_code = 2
            backoff = 1
        delay = backoff
        if exit_code == 4:
            backoff = min(backoff * 2, 30)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= delay:
                if remaining > 0:
                    time.sleep(remaining)
                return value, exit_code
        time.sleep(delay)


def _overlapping_paths(paths: set[str], other: set[str]) -> set[str]:
    def ancestors(path):
        parts = (path.casefold() if WINDOWS else path).split("/")
        return {"/".join(parts[:depth]) for depth in range(1, len(parts) + 1)}

    other_names = {path.casefold() if WINDOWS else path for path in other}
    other_ancestors = {parent for path in other for parent in ancestors(path)}
    return {path for path in paths if (path.casefold() if WINDOWS else path) in other_ancestors
            or ancestors(path) & other_names}


def _fast_forward_copy(root: Path, raw_local: set[str], report: dict) -> None:
    upstream = "@{upstream}"
    head = git_run(["rev-parse", "HEAD"], root).stdout.strip()
    staged = _git_paths(root, "diff", "--cached", "--name-only", "--no-renames", "--", *PROTECTED_PATHS)
    changed = _git_paths(root, "diff", "--name-only", "--no-renames", "--", *PROTECTED_PATHS)
    reference = _git_paths(root, "ls-files", "--others", "--", PROTECTED_PATHS[1])
    for path in sorted(staged | changed | reference):
        report["warnings"].append({"path": path, "reason": "Protected local change in a read-only copy."})

    merge = ["-c", "branch.main.mergeOptions=", "-c", "merge.autoStash=false",
             "merge", "--ff-only", "--no-overwrite-ignore", upstream]
    target = git_run(["rev-parse", upstream], root).stdout.strip()
    if target == head or git_run(["merge-base", "--is-ancestor", head, target], root, check=False).returncode:
        git_run(merge, root)
        return
    changes = git_run(["diff", "--raw", "--no-abbrev", "--no-renames", "-z",
                       head, target, "--", *PROTECTED_PATHS], root, binary=True).stdout.rstrip(b"\0")
    fields = changes.split(b"\0") if changes else []
    incoming = {}
    for metadata, path in zip(fields[::2], fields[1::2], strict=True):
        old_mode, mode, _, oid, _ = metadata[1:].split()
        incoming[path.decode("utf-8", errors="surrogateescape")] = (old_mode, mode, oid)
    removed_edits = {path for path in incoming.keys() & (staged | changed)
                     if path.lower().startswith("raw/") and incoming[path][1] == b"000000"
                     and os.path.lexists(root / path)}
    if removed_edits:
        names = ", ".join(repr(path) for path in sorted(removed_edits))
        raise CLIError(f"Upstream removed accepted originals with local changes: {names}. "
                       "Move the edited files outside raw/ before syncing.")
    overlaps = _overlapping_paths(set(incoming), staged | changed | reference | raw_local)
    if not overlaps:
        git_run(merge, root)
        return

    index = root / git_run(["rev-parse", "--git-path", "index"], root).stdout.strip()
    lock = index.with_name(index.name + ".lock")
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise CLIError("Another Git operation is using the index. Retry wiki sync after it finishes.") from exc
    try:
        os.close(descriptor)
        _fast_forward_preserving_paths(root, index, head, target, incoming, overlaps, staged, raw_local | reference,
                                       report)
    finally:
        lock.unlink()


def _fast_forward_preserving_paths(root, index, head, target, incoming, overlaps, staged, untracked, report):
    # read-tree can replace ignored working files. Apply the same protection
    # as merge --no-overwrite-ignore before asking it to update the worktree.
    ignored = _git_paths(root, "ls-files", "--others", "--ignored", "--exclude-standard")
    if ignored:
        incoming_other = _git_paths(root, "diff", "--name-only", "--no-renames",
                                    head, target, "--", *EDITABLE_PATHS)
        collisions = _overlapping_paths(ignored, incoming_other)
        if collisions:
            names = ", ".join(repr(path) for path in sorted(collisions))
            raise CLIError(f"Upstream changes would overwrite ignored local files: {names}.")
    staged_overlap = _overlapping_paths(staged, overlaps)
    entries = git_run(["ls-files", "--stage", "-z", "--", *PROTECTED_PATHS], root, binary=True).stdout
    staged_entries = {entry.split(b"\t", 1)[1]: entry for entry in entries.split(b"\0") if entry}
    deleted = {path for path in overlaps if b"000000" not in incoming[path][:2]
               and not os.path.lexists(root / path) and not _overlapping_paths({path}, untracked)}
    remove = b"0 " + b"0" * len(head)
    updates = [(incoming[path], _path_bytes(path)) for path in sorted(overlaps)]
    # Remove old entries first to handle file-to-directory changes and the reverse.
    drop = b"".join(remove + b"\t" + path + b"\0" for _, path in updates)
    add = b"".join(mode + b" " + oid + b"\t" + path + b"\0"
                   for (_, mode, oid), path in updates if mode != b"000000")
    with tempfile.TemporaryDirectory(prefix="wiki-sync-index-", dir=index.parent) as temporary:
        baseline = Path(temporary) / "baseline"
        working = Path(temporary) / "working"
        shutil.copyfile(index, working)
        git_run(["read-tree", head], root, index=baseline)
        for checkout in (baseline, working):
            git_run(["update-index", "-z", "--index-info"], root, index=checkout, input_data=drop + add, binary=True)
        # Hide the overlapping tree changes from the checkout. Git still checks
        # and applies every other fast-forward change with its usual safety rules.
        comparison = git_run(["write-tree"], root, index=baseline).stdout.strip()
        git_run(["update-index", "-q", "--refresh"], root, index=working)
        git_run(["read-tree", "-m", "-u", comparison, target], root, index=working)
        if deleted:
            git_run(["checkout-index", "-z", "--stdin"], root,
                    input_data=_path_list(deleted), binary=True, index=working)
            for row in report["warnings"]:
                if row["path"] in deleted:
                    row["reason"] = "Restored the accepted file to apply the upstream change."
        original = bytearray()
        for path in sorted(staged_overlap):
            name = _path_bytes(path)
            if name in staged_entries:
                original.extend(staged_entries[name] + b"\0")
            elif path not in deleted:
                original.extend(remove + b"\t" + name + b"\0")
        if original:
            git_run(["update-index", "-z", "--index-info"], root, index=working, input_data=bytes(original),
                    binary=True)
        git_run(["update-ref", "ORIG_HEAD", head], root)
        git_run(["update-ref", "-m", "wiki sync: fast-forward", "HEAD", target, head], root)
        os.replace(working, index)


def _sync_copy(root: Path, store: CredentialStore, *, quiet: bool, refresh_credential: bool,
               report: dict, quiet_seconds: int) -> str:
    server, wiki = copy_metadata(root)
    credentials = store.get(repo_key(root))
    if not credentials:
        raise CLIError("This copy has no saved wiki credential. Create it with wiki clone.")
    # Git may overwrite held bytes during a failed merge when its index says
    # to assume them unchanged. Refuse before staging or credential renewal.
    entries = git_run(["ls-files", "-v", "-z"], root, binary=True).stdout
    if any(entry[:1] == b"S" or entry[:1].islower() for entry in entries.split(b"\0") if entry):
        raise CLIError("Managed sync cannot safely use assume-unchanged or skip-worktree entries. "
                       "Preserve local edits and remove these flags, or use Git explicitly.")
    if git_run(["ls-files", "-u"], root).stdout.strip():
        raise CLIError("Resolve the existing merge conflicts before running wiki sync.")
    if git_run(["rev-parse", "--verify", "MERGE_HEAD"], root, check=False).returncode == 0:
        raise CLIError("Finish or abort the existing merge before running wiki sync.")
    for state in ("rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer"):
        state_path = Path(git_run(["rev-parse", "--git-path", state], root).stdout.strip())
        if (root / state_path).exists():
            raise CLIError("Finish the existing Git operation before running wiki sync.")
    if (git_run(["symbolic-ref", "--quiet", "--short", "HEAD"], root, check=False).stdout.strip() != "main"
            or git_run(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], root,
                       check=False).stdout.strip() != "origin/main"):
        raise CLIError("A managed wiki copy must be on main tracking origin/main.")
    for arguments in (["remote", "get-url", "--all", "origin"], ["remote", "get-url", "--push", "--all", "origin"]):
        if git_run(arguments, root).stdout.strip().splitlines() != [credentials["url"]]:
            raise CLIError("This copy's Git remote differs from its saved wiki credential. Repair it before syncing.")
    client = APIClient(server, store)
    policy = client.request("GET", f"/api/wikis/{wiki}/copy-access")
    if policy.get("local_copies") is not True:
        raise CLIError("Local copies are disabled or awaiting a permission update. Local work was preserved.")
    if policy.get("role") not in {"read", "contribute", "write", "admin"}:
        raise CLIError("The server returned an invalid copy permission. Local work was preserved.")
    requested_write = not store.agent() and credentials.get("requested_write", credentials.get("write", True))
    effective_write = requested_write and policy["role"] in {"write", "admin"}
    if refresh_credential or credentials.get("write", True) != effective_write:
        renewed = client.request("POST", f"/api/wikis/{wiki}/clone", json={"write": effective_write})
        if renewed["url"] != credentials["url"] or renewed["write"] != effective_write:
            raise CLIError("The server returned different Git-copy details. Local work was preserved.")
        credentials = {**renewed, "requested_write": requested_write}
        store.put(repo_key(root), credentials)
    if (root / ".gitattributes").is_file():
        git_run(["lfs", "install", "--local", "--skip-smudge"], root)
    staged_raw = _git_paths(root, "diff", "--cached", "--name-only", "--no-renames", "--diff-filter=A",
                            "--", PROTECTED_PATHS[0])
    if effective_write:
        _protect_evidence(root, staged_raw=staged_raw - {"raw"})
    if staged_raw:
        changed = _git_paths(root, "diff", "--name-only", "--no-renames", "--", PROTECTED_PATHS[0]) & staged_raw
        if changed:
            names = ", ".join(repr(path) for path in sorted(changed))
            raise CLIError(f"Staged raw/ additions differ from their local files: {names}. Keep the intended bytes "
                           "in the working copy and unstage the additions before syncing.")
        git_run(["--literal-pathspecs", "reset", "HEAD", "--pathspec-from-file=-", "--pathspec-file-nul"],
                root, input_data=_path_list(staged_raw), binary=True)
    raw = _raw_candidates(root, report["skipped"])
    fetched = bool(raw) or not effective_write
    if fetched:
        git_run(["fetch", "origin"], root, credentials)
    if raw:
        subject = None
        if not client.agent_id and policy["role"] in {"contribute", "write", "admin"}:
            identity = client.request("GET", "/api/me/access")
            if identity.get("credential_type") != "oauth" or not identity.get("subject"):
                raise CLIError("Managed raw/ intake requires the person's sign-in. Use wiki contribute as an agent.")
            subject = identity["subject"]
        _sync_submissions(root, client, wiki, raw, report, subject, quiet_seconds)
    if not effective_write:
        untracked = _git_paths(root, "ls-files", "--others", "--", PROTECTED_PATHS[0])
        _fast_forward_copy(root, untracked, report)
        _verify_merge_complete(root)
        if not quiet:
            print("Read-only local copy updated; local edits remain on this computer.")
        return "read-only"
    _check_merge_policy(root)
    pathspec = root / ".autocommit-pathspec"
    patterns = ([line.strip() for line in pathspec.read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.lstrip().startswith("#")] if pathspec.exists() else ["."])
    if not patterns:
        raise CLIError("The autocommit path list is empty. Configure the permitted paths before syncing.")
    staged = git_run(["diff", "--cached", "--name-only", "-z"], root).stdout
    included = git_run(["diff", "--cached", "--name-only", "-z", "--", *patterns, *EDITABLE_PATHS], root).stdout
    if staged != included:
        raise CLIError("Some staged changes are excluded from wiki sync. Unstage or commit them explicitly first.")
    git_run(["add", "--all", "--", *patterns, *EDITABLE_PATHS], root)
    _protect_evidence(root)
    changes = git_run(["diff", "--cached", "--quiet"], root, check=False)
    if changes.returncode == 1:
        git_run(["commit", "-m", "Update wiki from local copy"], root)
    elif changes.returncode:
        raise CLIError("Git could not inspect the staged changes.")
    if not fetched:
        git_run(["fetch", "origin"], root, credentials)
    # Ignore automatic side selection, rerere replay and autostashing held work.
    git_run(["-c", "branch.main.mergeOptions=", "-c", "merge.default=text",
             "-c", "merge.autoStash=false", "-c", "rerere.enabled=false",
             "merge", "--strategy=ort", "--no-edit", "--no-overwrite-ignore", "@{upstream}"], root, credentials)
    _verify_merge_complete(root)
    _check_merge_policy(root)  # Include attributes introduced by the incoming tree.
    git_run(["push", "origin", "HEAD:main"], root, credentials)
    if not quiet:
        print("Local copy synced.")
    return "synced"


def sync_all(root: Path, store: CredentialStore, *, quiet_seconds: int | None = None) -> list[dict[str, Any]]:
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise CLIError("Choose an existing folder containing managed wiki copies.")
    results = []
    for directory in sorted(root.iterdir()):
        result = {"directory": str(directory)}
        try:
            if directory.is_symlink() or not directory.is_dir() or not (directory / ".git").exists():
                continue
            marked = git_run(["config", "--local", "--get-regexp", r"^wikihub\.(server|wiki)$"],
                             directory, check=False)
            if marked.returncode == 1:  # Ordinary repositories belong to the operator's Git sync.
                continue
            if marked.returncode:
                raise CLIError("Git could not inspect this copy's Wiki Hub metadata. Local work was preserved.")
            _, result["wiki"] = copy_metadata(directory)
            result["status"] = sync(directory, store, quiet=True, report=result, quiet_seconds=quiet_seconds)
        except (CLIError, httpx.HTTPError, OSError, ValueError, KeyError) as exc:
            result.update(status="failed", error=str(exc))
        results.append(result)
    return results


def discover_copies(root: Path, client: APIClient) -> list[dict[str, Any]]:
    """Create missing eligible copies only after an explicit discovery request."""
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise CLIError("Choose an existing folder for discovered wiki copies.")
    results = []
    try:
        with file_lock(root / ".wiki-hub-discovery.lock", timeout=0):
            existing = set()
            for directory in root.iterdir():
                if directory.is_symlink() or not directory.is_dir() or not (directory / ".git").exists():
                    continue
                try:
                    existing.add(copy_metadata(directory))
                except CLIError:
                    pass  # The ordinary batch pass reports broken managed metadata.
            catalog = client.request("GET", "/api/wikis")
            if not isinstance(catalog, list) or any(
                not isinstance(wiki, dict) or not isinstance(wiki.get("slug"), str)
                or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", wiki["slug"]) for wiki in catalog
            ):
                raise CLIError("The server returned an invalid wiki name; discovery stopped.")
            for wiki in catalog:
                slug = wiki["slug"]
                if (client.server, slug) in existing:
                    continue
                directory = root / slug
                result = {"directory": str(directory), "wiki": slug}
                try:
                    if directory.exists() or directory.is_symlink():
                        raise CLIError("The destination already exists. Preserve it and choose another copy location.")
                    policy = client.request("GET", f"/api/wikis/{slug}/copy-access")
                    if policy.get("local_copies") is not True:
                        result.update(status="skipped",
                                      reason="Local copies are disabled or awaiting a permission update.")
                    elif policy.get("role") not in {"read", "contribute", "write", "admin"}:
                        raise CLIError("The server returned an invalid copy permission.")
                    else:
                        clone(
                            client,
                            slug,
                            directory,
                            read_only=policy["role"] not in {"write", "admin"},
                            requested_write=not client.store.agent(),
                            quiet=True,
                        )
                        existing.add((client.server, slug))
                        result["status"] = "cloned"
                except (CLIError, httpx.HTTPError, OSError, ValueError, KeyError) as exc:
                    result.update(status="failed", error=str(exc))
                results.append(result)
    except FileLockTimeoutError as exc:
        raise CLIError("Another discovery is using this folder. Retry after it finishes.") from exc
    return results


def offer_drive(client: APIClient, store: CredentialStore, ask=input) -> None:
    """After a Windows sign-in, offer the drive once when the server provides one."""
    from . import drive_client

    if not (WINDOWS and sys.stdin.isatty()):
        return
    try:
        status = client.request("GET", "/api/drive")
        with store.locked():
            known = client.server in store._read().get("drives", {})
        if known or not status.get("enabled"):
            return
        if ask("Add the Wiki drive to Explorer? [Y/n] ").strip().lower() in ("", "y", "yes"):
            drive_client.connect(client, store)
    except (CLIError, httpx.HTTPError, OSError, DriveClientError) as exc:
        print(f"wiki: the Wiki drive was not added ({exc}). Run wiki drive connect to retry.", file=sys.stderr)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="wiki", description="Use your wiki-hub wikis.")
    result.add_argument("--server", help="wiki-hub URL (or WIKI_SERVER_URL)")
    result.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = result.add_subparsers(dest="command", required=True)
    login = sub.add_parser("login", help="Sign in with your passkey")
    login.add_argument("--no-browser", action="store_true")
    create = sub.add_parser("create")
    create.add_argument("slug")
    create.add_argument("--title")
    create.add_argument("--owner", help="Exact wiki owner's human subject; operator receives no implicit share")
    rename = sub.add_parser("rename", help="Rename a wiki title without changing its short name")
    rename.add_argument("wiki")
    rename.add_argument("title")
    rename.add_argument("--expected-title", required=True, help="Current title, used to reject concurrent changes")
    rename.add_argument("--no-update-index", action="store_true", help="Leave the index heading unchanged")
    refile = sub.add_parser("refile", help="Move an accepted original or bundle and update its citations")
    refile.add_argument("wiki", metavar="WIKI")
    refile.add_argument("source", metavar="SRC", help="Exact source path within raw/")
    refile.add_argument("destination", metavar="DEST", help="Unused destination path within raw/")
    refile.add_argument("--json", action="store_true", help="Print the queued job as JSON")
    names = sub.add_parser("short-name", help="Read or change the preferred name; storage identity stays stable")
    name_commands = names.add_subparsers(dest="name_command", required=True)
    name_read = name_commands.add_parser("get")
    name_read.add_argument("wiki")
    name_set = name_commands.add_parser("set")
    name_set.add_argument("wiki")
    name_set.add_argument("short_name")
    name_set.add_argument("--expected-short-name", required=True)
    name_set.add_argument("--expected-name-version", type=int, required=True)
    attempts = sub.add_parser('creation-attempt',
                              help='Inspect or retire incomplete creation; storage cleanup stays pending')
    attempt_commands = attempts.add_subparsers(dest='attempt_command', required=True)
    attempt_commands.add_parser('list')
    for action in ('inspect', 'retire'):
        attempt_commands.add_parser(action).add_argument('wiki', help='Exact canonical creation name')
    transfer = sub.add_parser("transfer-owner", help="Transfer a wiki you own; retain the operation ID for retries")
    transfer.add_argument("wiki")
    transfer.add_argument("subject")
    transfer.add_argument("--operation-id", required=True)
    transfer.add_argument("--expected-owner", required=True)
    transfer.add_argument("--expected-version", type=int, required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--include-archived", action="store_true")
    listing.add_argument("--trash", action="store_true", help="List only Trash, including exact purge deadlines")
    for action, help_ in (("delete", "Move a wiki to Trash for 30 days"),
                          ("restore", "Restore a wiki from Trash to its previous state"),
                          ("purge", "Permanently delete a wiki from Trash; irreversible")):
        command = sub.add_parser(action, help=help_)
        command.add_argument("wiki")
        if action == "purge":
            command.add_argument("--confirm", required=True, help="Repeat the exact wiki slug; all content is lost")
    for action in ("archive", "reopen"):
        command = sub.add_parser(action, help="Seal a wiki's content" if action == "archive" else "Reopen a wiki")
        command.add_argument("wiki")
    identity = sub.add_parser("whoami", help="Show your immutable sign-in subject for a wiki owner to share with")
    identity.add_argument("--access", action="store_true", help="Include your current effective wiki permissions")
    wiki_settings = sub.add_parser("settings", help="Inspect or change a wiki's description or Git-copy policy")
    wiki_settings.add_argument("wiki")
    changes = wiki_settings.add_mutually_exclusive_group()
    changes.add_argument("--local-copies", choices=("allow", "deny"))
    changes.add_argument("--description", help="what the wiki covers, shown when choosing a wiki; empty to clear")
    user = sub.add_parser("user", help="Manage per-person settings as the configured owner")
    users = user.add_subparsers(dest="user_command", required=True)
    user_settings = users.add_parser("set")
    user_settings.add_argument("subject")
    user_settings.add_argument("--local-copies", choices=("allow", "deny"))
    for action in ("status", "suspend", "resume"):
        user_action = users.add_parser(action)
        user_action.add_argument("subject", help="Exact human subject from wiki whoami")
    agent = sub.add_parser("agent", help="Manage separately scoped agent credentials")
    agents = agent.add_subparsers(dest="agent_command", required=True)
    add_agent = agents.add_parser("add")
    add_agent.add_argument("name")
    add_agent.add_argument("--directory", type=Path, help="New private configuration directory for this agent")
    add_agent.add_argument("--workload-client", help="Bind an existing Pocket ID workload; issues no local key")
    add_agent.add_argument("--owner", help="Owner identity subject for a workload agent")
    agents.add_parser("list")
    revoke_agent = agents.add_parser("revoke")
    revoke_agent.add_argument("id")
    for name in ("access", "share", "unshare"):
        command = sub.add_parser(
            name, epilog="Manage access on the web: open your Wiki Hub server, then My wikis → Share.")
        command.add_argument("wiki")
        if name != "access":
            command.add_argument("subject", help="Exact subject from the recipient's wiki whoami")
        if name == "share":
            command.add_argument("--role", choices=("read", "contribute", "write", "admin"), default="read")
    contribute = sub.add_parser("contribute")
    contribute.add_argument("wiki")
    contribute.add_argument("source", type=Path)
    contribute.add_argument("--instructions", default="")
    contribute.add_argument("--to", metavar="FOLDER",
                            help="File into an exact folder below raw/ instead of automatic filing.")
    contribute.add_argument("--submission-id", help="Reuse returns the retained job after a lost reply; "
                            "rerun an interrupted ingest with a new ID")
    status = sub.add_parser("status")
    status.add_argument("job")
    status.add_argument("--wait", action="store_true", help="Poll until terminal or uncertain")
    status.add_argument("--timeout", type=int, metavar="SECONDS", help="Maximum seconds to wait (requires --wait)")
    status.add_argument("--json", action="store_true", help="Print the final or last observed job as JSON (default)")
    jobs = sub.add_parser("jobs", help="Find retained ingestion and rollback jobs")
    jobs.add_argument("wiki")
    jobs.add_argument("--status", choices=("queued", "running", "publishing", "uncertain", "completed", "failed",
                                           "interrupted"))
    jobs.add_argument("--limit", type=int, default=50)
    jobs.add_argument("--before", help="Pagination cursor from next_before")
    search = sub.add_parser("search")
    search.add_argument("wiki")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    read = sub.add_parser("read")
    read.add_argument("wiki")
    read.add_argument("path")
    read.add_argument("--revision", help="Full accepted commit hash returned by search")
    docs = sub.add_parser("docs", help="Download preserved original sources")
    documents = docs.add_subparsers(dest="docs_command", required=True)
    get = documents.add_parser("get", help="Save one original without overwriting a local file")
    get.add_argument("wiki")
    get.add_argument("path", help="Source path under raw/, as cited by the wiki")
    get.add_argument("--output", required=True, type=Path)
    get.add_argument("--revision", help="Download the source bytes at this accepted commit")
    local = sub.add_parser("clone")
    local.add_argument("wiki")
    local.add_argument("directory", type=Path)
    local.add_argument("--read-only", action="store_true", help="Request a read-only repository credential")
    synchronize = sub.add_parser("sync")
    synchronize.add_argument("directory", nargs="?", type=Path)
    synchronize.add_argument("--all", action="store_true", help="Sync managed copies directly inside --root")
    synchronize.add_argument("--discover", action="store_true",
                             help="Also create missing eligible copies from the signed-in server")
    synchronize.add_argument("--root", type=Path, help="Folder containing existing managed copies")
    synchronize.add_argument("--quiet", type=int, metavar="SECONDS",
                             help="Seconds a raw/ drop must be stable (default: wikihub.quietSeconds or 20)")
    synchronize.add_argument("--json", action="store_true", help="Print structured copy results and submissions")
    synchronize.add_argument("--refresh-credential", action="store_true",
                             help="Replace a single copy's revoked Git credential without changing local files")
    history = sub.add_parser("log")
    history.add_argument("wiki")
    rollback = sub.add_parser("rollback")
    rollback.add_argument("wiki")
    rollback.add_argument("revision")
    sub.add_parser("mcp", help="Run the wiki tools over local MCP stdio")
    drive = sub.add_parser("drive", help="Use the Wiki network drive")
    drives = drive.add_subparsers(dest="drive_command", required=True)
    connect = drives.add_parser("connect", help="Add the Wiki drive to this computer")
    connect.add_argument("--letter", help="Drive letter on Windows (default: W: or the next free letter)")
    connect.add_argument("--name", help="Device name shown to you and the owner")
    connect.add_argument("--label", default="Wiki", help="Explorer label on Windows")
    drive_status = drives.add_parser("status", help="Show the drive, its wikis and your devices")
    drive_status.add_argument("--all", action="store_true", help="Include revoked devices")
    drive_ingest = drives.add_parser("ingest-now", help="Submit a waiting drive drop before the daily cap resets")
    drive_ingest.add_argument("path", help="Drive path or selector from wiki drive status")
    drives.add_parser("disconnect", help="Remove the drive and revoke this computer's credential")
    devices = drives.add_parser("devices", help="List drive devices")
    devices.add_argument("--subject", help="Another person's subject (configured owner only)")
    revoke_device = drives.add_parser("revoke", help="Revoke a drive device")
    revoke_device.add_argument("id")
    session = sub.add_parser("session", help="Use hosted conversations on wikis you can read")
    sessions = session.add_subparsers(dest="session_command", required=True)
    sessions.add_parser("open", help="Open, or return, your session for a wiki").add_argument("wiki")
    sessions.add_parser("list", help="List your sessions and current availability")
    for action, help_ in (("stop", "Stop a session; unpublished edits are kept"),
                          ("resume", "Resume a session with your current access")):
        sessions.add_parser(action, help=help_).add_argument("id", help="Session ID from wiki session list")
    for action in ("conversation", "status", "submit", "events", "cancel"):
        command = sessions.add_parser(action, help="Control your hosted conversation; keep request IDs for recovery")
        command.add_argument("id", help="Hosted session ID")
        command.add_argument("--request-id", required=True, help="32 lowercase hex digits; preserve across recovery")
        if action == "conversation":
            command.add_argument("--new", action="store_true", help="Explicitly start an empty conversation")
        else:
            command.add_argument("conversation", help="Conversation ID")
        if action == "submit":
            command.add_argument("prompt")
        elif action == "events":
            command.add_argument("--after", type=int, default=0)
        elif action == "cancel":
            command.add_argument("turn")
    return result


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Windows pipes default to the ANSI code page, which cannot encode many wiki names and pages.
        if hasattr(stream, "reconfigure") and (stream.encoding or "").lower().replace("-", "") != "utf8":
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    try:
        store = CredentialStore()
        if store.agent() and args.command in ("login", "agent"):
            raise CLIError("Use your human sign-in configuration for login or agent management.")
        if args.command == "sync":
            if args.quiet is not None and args.quiet < 0:
                raise CLIError("--quiet must be a nonnegative number of seconds.")
            if args.all:
                if args.refresh_credential:
                    raise CLIError("--refresh-credential applies to a single copy; pass its directory.")
                if args.directory is not None or args.root is None:
                    raise CLIError("Use wiki sync --all --root DIRECTORY for batch synchronization.")
                discovered = []
                if args.discover:
                    server = args.server or os.environ.get("WIKI_SERVER_URL") or store.server()
                    if not server:
                        raise CLIError("Sign in to a server before discovering wiki copies.")
                    try:
                        discovered = discover_copies(args.root, APIClient(server, store))
                    except (CLIError, httpx.HTTPError, OSError, ValueError, KeyError) as exc:
                        discovered = [{"directory": str(args.root.expanduser().resolve()),
                                       "status": "failed", "error": str(exc)}]
                results = sync_all(args.root, store, quiet_seconds=args.quiet)
                # Newly created copies already reflect accepted history. Include their
                # sync result once, while retaining skipped/failed discovery outcomes.
                copied = {row["directory"] for row in results}
                results.extend(row for row in discovered if row["status"] != "cloned" or row["directory"] not in copied)
                failed = any(row["status"] == "failed" for row in results)
                if args.json:
                    print(json.dumps({"copies": results, "ok": not failed}, ensure_ascii=False))
                else:
                    for row in results:
                        print(f"{row['directory']}: {row['status']}" + (f" — {row['error']}" if "error" in row else ""))
                        _print_sync_report(row)
                    if not results:
                        print("No managed wiki copies found in this folder.")
                return 1 if failed else 0
            if args.root is not None or args.discover:
                raise CLIError("--root and --discover require wiki sync --all.")
            if args.json:
                report = {}
                try:
                    report["status"] = sync(args.directory or Path.cwd(), store, quiet=True,
                                            refresh_credential=args.refresh_credential, report=report,
                                            quiet_seconds=args.quiet)
                except (CLIError, httpx.HTTPError, OSError, ValueError, KeyError) as exc:
                    report.update(status="failed", error=str(exc))
                print(json.dumps(report, ensure_ascii=False))
                return int(report["status"] == "failed")
            sync(args.directory or Path.cwd(), store, refresh_credential=args.refresh_credential,
                 quiet_seconds=args.quiet)
            return 0
        server = args.server or os.environ.get("WIKI_SERVER_URL") or store.server()
        if not server:
            raise CLIError("Set the server with wiki --server https://wiki.example.com login.")
        client = APIClient(server, store)
        if args.command == "login":
            client.login(open_browser=not args.no_browser)
            offer_drive(client, store)
            return 0
        if args.command == "drive":
            from . import drive_client

            if args.drive_command == "connect":
                drive_client.connect(client, store, letter=args.letter, name=args.name, label=args.label)
                return 0
            if args.drive_command == "disconnect":
                result = drive_client.disconnect(client, store)
                return 1 if result.get("pending") else 0
            if args.drive_command == "status":
                value = drive_client.status(client, store, revoked=args.all)
            elif args.drive_command == "ingest-now":
                value = client.request("POST", "/api/drive/ingest-now", json={"path": args.path})
            elif args.drive_command == "devices":
                value = client.request("GET", "/api/drive/devices",
                                       params={"subject": args.subject} if args.subject else None)
            else:
                value = client.request("POST", f"/api/drive/devices/{args.id}/revoke")
            print(json.dumps(value, indent=2, ensure_ascii=False))
            return 1 if args.drive_command == "revoke" and value.get("pending") else 0
        if args.command == "clone":
            clone(client, args.wiki, args.directory, read_only=args.read_only)
            return 0
        if args.command == "docs":
            client.download(args.wiki, args.path, args.output, args.revision)
            return 0
        if args.command == "mcp":
            from .log_identity import configure_logging
            from .mcp import create_mcp

            configure_logging()
            create_mcp(HTTPService(client), subject_provider=lambda: "cli", errors=(CLIError,)).run(transport="stdio")
            return 0
        if args.command == "create":
            value = client.request("POST", "/api/wikis", json={"slug": args.slug, "title": args.title or args.slug,
                                                              **({"owner": args.owner} if args.owner else {})})
        elif args.command == "rename":
            value = client.request("PATCH", f"/api/wikis/{args.wiki}", json={
                "title": args.title, "expected_title": args.expected_title, "update_index": not args.no_update_index})
        elif args.command == "refile":
            value = client.request("POST", f"/api/wikis/{args.wiki}/refile",
                                   json={"source": args.source, "destination": args.destination})
            if not args.json:
                print(f"Queued refile: {value['source']} → {value['destination']} "
                      f"(job {value['job_id']}). Check with wiki status {value['job_id']}.")
                return 0
        elif args.command == 'creation-attempt':
            if args.attempt_command == 'list':
                value = client.request('GET', '/api/creation-attempts')
            else:
                if not re.fullmatch(r'[a-z][a-z0-9-]{0,62}', args.wiki):
                    raise CLIError('Choose a valid canonical creation name.')
                path = '/api/creation-attempts/' + args.wiki
                value = client.request('GET', path) if args.attempt_command == 'inspect' else client.request(
                    'POST', path + '/retire', json={})
                if args.attempt_command == 'retire':
                    print(json.dumps(value, indent=2, ensure_ascii=False))
                    if (not isinstance(value, dict) or value.get('wiki') != args.wiki
                            or value.get('status') != 'retired' or value.get('cleanup_pending') is not True):
                        raise CLIError('Retirement is unconfirmed. Inspect the creation attempt before retrying.')
                    print('wiki: Attempt retired; backend storage cleanup remains pending.', file=sys.stderr)
                    return 0
        elif args.command == "short-name":
            if args.name_command == "get":
                value = client.request("GET", f"/api/wikis/{args.wiki}/short-name")
            else:
                value = client.request("PATCH", f"/api/wikis/{args.wiki}/short-name", json={
                    "short_name": args.short_name, "expected_short_name": args.expected_short_name,
                    "expected_name_version": args.expected_name_version})
        elif args.command == "transfer-owner":
            value = client.request("POST", f"/api/wikis/{args.wiki}/ownership", json={
                "owner": args.subject, "operation_id": args.operation_id, "expected_owner": args.expected_owner,
                "expected_version": args.expected_version})
        elif args.command == "agent":
            if args.agent_command == "add":
                if args.workload_client is not None:
                    if args.directory:
                        raise CLIError("A workload keeps its existing identity configuration; omit --directory.")
                    value = client.request("POST", "/api/agents/workloads",
                                           json={"name": args.name, "client_id": args.workload_client,
                                                 **({"owner": args.owner} if args.owner else {})})
                    print(json.dumps(value, indent=2))
                    return 0
                if args.owner:
                    raise CLIError("--owner requires --workload-client.")
                directory = args.directory.expanduser().absolute() if args.directory else None
                if directory and directory.exists():
                    raise CLIError("Choose a new private configuration directory for the agent.")
                value = client.request("POST", "/api/agents", json={"name": args.name})
                credential = value.pop("credential")
                directory = directory or store.directory / "agents" / value["id"].replace(":", "-")
                try:
                    directory.mkdir(mode=0o700, parents=True)  # Never reuse another principal's directory.
                    agent_store = CredentialStore(directory)
                    agent_store.set_server(server)
                    agent_store.set_agent(value["id"])
                    agent_store.put(agent_key(server, value["id"]), {"access_token": credential})
                except Exception:
                    client.request("POST", f"/api/agents/{value['id']}/revoke")
                    raise
                value["config_directory"] = str(directory)
            elif args.agent_command == "list":
                value = client.request("GET", "/api/agents")
            else:
                value = client.request("POST", f"/api/agents/{args.id}/revoke")
        elif args.command == "list":
            value = (client.request("GET", "/api/wikis", params={"trash": "true"}) if args.trash else
                     client.request("GET", "/api/wikis", params={"include_archived": "true"})
                     if args.include_archived else client.request("GET", "/api/wikis"))
        elif args.command in {"delete", "restore", "purge"}:
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", args.wiki):
                raise CLIError("Choose a valid wiki slug.")
            path = f"/api/wikis/{args.wiki}"
            if args.command == "purge":
                if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", args.confirm):
                    raise CLIError("--confirm must be the canonical wiki slug. Permanent deletion is irreversible.")
                value = client.request("DELETE", path, json={"confirm": args.confirm})
            else:
                value = client.request("POST", path + ("/trash" if args.command == "delete" else "/restore"), json={})
            print(json.dumps(value, indent=2, ensure_ascii=False))
            if (not isinstance(value, dict) or not isinstance(value.get("wiki"), str)
                    or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", value["wiki"])
                    or value.get("requested_name", value["wiki"]) != args.wiki
                    or (args.command == "purge" and value["wiki"] != args.confirm)):
                raise CLIError("The result could not be confirmed. Check wiki list --trash before retrying.")
            if value.get("pending"):
                print("wiki: The update is pending. Check wiki list --trash before retrying; "
                      "completion has not been confirmed.", file=sys.stderr)
                return 1
            expected = {"delete": {"trashed"}, "restore": {"ready", "archived", "initializing"}, "purge": {"purged"}}
            if value.get("pending") is not False or value.get("status") not in expected[args.command]:
                raise CLIError("The result could not be confirmed. Check wiki list --trash before retrying.")
            return 0
        elif args.command in {"archive", "reopen"}:
            value = client.request("POST", f"/api/wikis/{args.wiki}/archive",
                                   json={"archived": args.command == "archive"})
        elif args.command == "whoami":
            value = client.request("GET", "/api/me/access" if args.access else "/api/me")
        elif args.command == "settings":
            path = f"/api/wikis/{args.wiki}/settings"
            value = (client.request("POST", path, json={"description": args.description})
                     if args.description is not None else
                     client.request("GET", path) if args.local_copies is None else
                     client.request("POST", path, json={"local_copies": args.local_copies == "allow"}))
        elif args.command == "user":
            if args.user_command == "set":
                value = (client.request("GET", "/api/users/settings", params={"subject": args.subject})
                         if args.local_copies is None else client.request("POST", "/api/users/settings", json={
                             "subject": args.subject, "local_copies": args.local_copies == "allow"}))
            elif args.user_command == "status":
                value = client.request("GET", "/api/users/status", params={"subject": args.subject})
            else:
                value = client.request("POST", "/api/users/status", json={
                    "subject": args.subject, "suspended": args.user_command == "suspend"})
        elif args.command == "access":
            value = client.request("GET", f"/api/wikis/{args.wiki}/access")
        elif args.command in ("share", "unshare"):
            data = {"subject": args.subject}
            if args.command == "share":
                data["role"] = args.role
            value = client.request("POST", f"/api/wikis/{args.wiki}/{args.command}", json=data)
        elif args.command == "contribute":
            data = args.source.read_bytes()
            _check_source_bytes(data, str(args.source))
            value = client.submit(args.wiki, args.source.name, base64.b64encode(data).decode(),
                                  args.instructions, args.submission_id, folder=args.to)
        elif args.command == "status":
            if args.timeout is not None and (not args.wait or args.timeout < 0):
                raise CLIError("--timeout requires --wait and a nonnegative number of seconds.")
            if args.wait:
                value, exit_code = wait_for_job(client, args.job, args.timeout)
                print(json.dumps(value, indent=2, ensure_ascii=False))
                if exit_code == 2:
                    print(f"Timed out waiting for job {args.job}.", file=sys.stderr)
                elif exit_code == 4:
                    print(f"Could not observe job {args.job}. Check its status again.", file=sys.stderr)
                return exit_code
            value = client.request("GET", f"/api/jobs/{args.job}")
        elif args.command == "jobs":
            value = asyncio.run(HTTPService(client).jobs("cli", args.wiki, args.status, args.limit, args.before))
        elif args.command == "search":
            value = client.request(
                "GET", f"/api/wikis/{args.wiki}/search", params={"q": args.query, "limit": args.limit}
            )
        elif args.command == "read":
            params = {"path": args.path}
            if args.revision is not None:
                params["revision"] = args.revision
            value = client.request("GET", f"/api/wikis/{args.wiki}/page", params=params)
            if args.revision is not None and (not isinstance(value, dict) or value.get("revision") != args.revision):
                raise CLIError("The server did not confirm the requested revision. No pinned read was returned.")
            if isinstance(value, dict) and "content" in value:
                print(value["content"])
                return 0
        elif args.command == "log":
            value = client.request("GET", f"/api/wikis/{args.wiki}/history")
        elif args.command == "session":
            value = session_command(client, args)
        else:
            value = client.request("POST", f"/api/wikis/{args.wiki}/rollback", json={"revision": args.revision})
        print(json.dumps(value, indent=2, ensure_ascii=args.command == "session"))
        return 0
    except (CLIError, httpx.HTTPError, OSError, ValueError, KeyError, DriveClientError) as exc:
        # HTTP exceptions can include a URL. Credentials never enter our URLs.
        print(f"wiki: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
