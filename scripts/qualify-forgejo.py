#!/usr/bin/env python3
"""Qualify Forgejo purge boundaries using ONLY a newly created local instance.

Run with the project's Python environment; supply a previously verified native
Forgejo 17 binary. No existing server URL, config, credentials or data are accepted.
The receipt is synthetic and contains no credentials or captured server responses.
"""

import argparse
import base64
import hashlib
import json
import os
import pwd
import socket
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

from wiki_hub import forgejo as forgejo_module
from wiki_hub.forgejo import Forgejo, ForgejoError


class NativeForgejo:
    def __init__(self, binary, root):
        self.binary, self.root = binary, root
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.config = root / "app.ini"
        self.data = root / "data"
        self.config.write_text(f"""APP_NAME = Synthetic qualification
RUN_USER = {pwd.getpwuid(os.getuid()).pw_name}
RUN_MODE = prod
[database]
DB_TYPE = sqlite3
PATH = {root}/forgejo.db
[server]
PROTOCOL = http
HTTP_ADDR = 127.0.0.1
HTTP_PORT = {self.port}
ROOT_URL = {self.url}/
APP_DATA_PATH = {self.data}
DISABLE_SSH = true
LFS_START_SERVER = true
OFFLINE_MODE = true
[repository]
ROOT = {root}/repositories
[lfs]
PATH = {root}/lfs
[git]
HOME_PATH = {root}/git-home
[security]
INSTALL_LOCK = true
[service]
DISABLE_REGISTRATION = true
REQUIRE_SIGNIN_VIEW = true
[mailer]
ENABLED = false
[cron]
ENABLED = false
[log]
MODE = console
LEVEL = Error
""")
        # Forgejo invokes Git (including config --global during initialization).
        # Neither inherited Git overrides nor user/system config may escape this
        # disposable instance, even when Forgejo replaces HOME for its Git child.
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith(("FORGEJO", "GITEA", "GIT_"))}
        git_home = root / "git-home"
        git_home.mkdir(mode=0o700)
        self.env.update({
            "HOME": str(git_home), "XDG_CONFIG_HOME": str(git_home / ".config"),
            "GNUPGHOME": str(git_home / ".gnupg"), "TMPDIR": str(root),
            "GIT_CONFIG_GLOBAL": str(git_home / ".gitconfig"),
            "GIT_CONFIG_SYSTEM": str(git_home / "system.gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        self.process = None
        self.log = (root / "server.log").open("wb")
        self.client = httpx.Client(base_url=self.url + "/api/v1", timeout=15, trust_env=False,
                                   auth=("fixture-admin", "Synthetic-fixture-password-55!"))

    def command(self, *args):
        result = subprocess.run([str(self.binary), "--work-path", str(self.root),
                                 "--config", str(self.config), *args], env=self.env, cwd=self.root,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60, check=False)
        if result.returncode:
            raise RuntimeError(f"Disposable native command failed (exit {result.returncode}).")
        return result.stdout.decode()

    def start(self):
        self.process = subprocess.Popen([str(self.binary), "--work-path", str(self.root),
                                         "--config", str(self.config), "web"], env=self.env, cwd=self.root,
                                        stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(200):
            if self.process.poll() is not None:
                raise RuntimeError("Disposable Forgejo exited before readiness.")
            try:
                if self.client.get(self.url + "/api/healthz", auth=None).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        raise RuntimeError("Disposable Forgejo readiness timed out.")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)

    def close(self):
        self.stop()
        self.client.close()
        self.log.close()

    def request(self, method, path, expected=200, **kwargs):
        response = self.client.request(method, path, **kwargs)
        assert response.status_code == expected, (method, path, response.status_code, expected)
        return response.json() if response.content else None

    def repo(self, name):
        return self.request("POST", "/user/repos", expected=201, json={
            "name": name, "private": True, "auto_init": True, "default_branch": "main"})

    def path(self, name):
        return f"/repos/fixture-admin/{name}"

    def associations(self, oid):
        # Disposable DB observations only; never mutate backend metadata.
        with sqlite3.connect(f"file:{self.root}/forgejo.db?mode=ro", uri=True) as connection:
            return connection.execute("SELECT repository_id FROM lfs_meta_object WHERE oid=? ORDER BY repository_id",
                                      (oid,)).fetchall()

    def object_path(self, oid):
        return self.root / "lfs" / oid[:2] / oid[2:4] / oid[4:]

    def lfs(self, name, content, operation="upload"):
        oid = hashlib.sha256(content).hexdigest()
        response = self.client.post(self.url + f"/fixture-admin/{name}.git/info/lfs/objects/batch",
                                    headers={"Accept": "application/vnd.git-lfs+json",
                                             "Content-Type": "application/vnd.git-lfs+json"}, json={
            "operation": operation, "transfers": ["basic"], "objects": [{"oid": oid, "size": len(content)}]})
        assert response.status_code == 200, ("lfs batch", response.status_code)
        obj = response.json()["objects"][0]
        if operation == "upload" and "upload" in obj.get("actions", {}):
            action = obj["actions"]["upload"]
            assert action["href"].startswith(self.url + "/")
            uploaded = self.client.put(action["href"], content=content, headers=action.get("header", {}))
            assert uploaded.status_code == 200, ("lfs upload", uploaded.status_code)
        if operation == "download":
            action = obj.get("actions", {}).get("download")
            if action is None:
                return None
            assert action["href"].startswith(self.url + "/")
            downloaded = self.client.get(action["href"], headers=action.get("header", {}))
            assert downloaded.status_code == 200
            return downloaded.content
        return oid


class RaceTransport(httpx.BaseTransport):
    """Interleave real server mutations after a real matching GET response."""
    def __init__(self, path, mutate, drop_reply=False):
        self.inner = httpx.HTTPTransport(trust_env=False)
        self.path, self.mutate, self.drop_reply = path, mutate, drop_reply
        self.deletes = 0
        self.triggered = False

    def handle_request(self, request):
        response = self.inner.handle_request(request)
        response.read()
        if request.method == "DELETE":
            self.deletes += 1
            if self.drop_reply:
                response.close()
                raise httpx.ReadError("Synthetic lost reply", request=request)
        if request.method == "GET" and request.url.path == self.path and not self.triggered:
            self.triggered = True
            self.mutate()
        return response

    def close(self):
        self.inner.close()


def qualify(native, checks):
    native.start()
    native.command("admin", "user", "create", "--username", "fixture-admin", "--email",
                   "fixture-admin@example.invalid", "--password", "Synthetic-fixture-password-55!",
                   "--admin", "--must-change-password=false")
    assert native.request("GET", "/user")["is_admin"]
    swagger = native.client.get(native.url + "/swagger.v1.json").json()
    paths = swagger["paths"]
    assert "delete" not in paths["/repositories/{id}"]
    assert "delete" in paths["/repos/{owner}/{repo}"]
    checks.append("native_openapi_has_no_id_bound_delete")

    native.request("POST", "/admin/users", expected=201, json={
        "username": "fixture-target", "email": "fixture-target@example.invalid",
        "password": "Synthetic-fixture-password-55!", "must_change_password": False})
    settings = SimpleNamespace(forgejo_url=native.url)
    for mode in ("replace", "rename", "transfer"):
        for negative in (False, True):
            name = f"race-{mode}-{'unsafe' if negative else 'adapter'}"
            original = native.repo(name)
            replacement = []

            def mutate(mode=mode, name=name, replacement=replacement):
                if mode == "rename":
                    native.request("PATCH", native.path(name), json={"name": name + "-moved"})
                elif mode == "transfer":
                    native.request("POST", native.path(name) + "/transfer", expected=202,
                                   json={"new_owner": "fixture-target"})
                else:
                    native.request("DELETE", native.path(name), expected=204)
                replacement.append(native.repo(name))

            transport = RaceTransport("/api/v1" + native.path(name), mutate)
            with httpx.Client(base_url=native.url + "/api/v1", auth=native.client.auth,
                              transport=transport, timeout=15, trust_env=False) as client:
                adapter = Forgejo(settings, client)
                if negative:
                    # Historical unsafe algorithm, deliberately confined to this instance.
                    assert client.get(native.path(name)).json()["id"] == original["id"]
                    assert client.delete(native.path(name)).status_code == 204
                    assert native.client.get(f"/repositories/{replacement[0]['id']}").status_code == 404
                    assert transport.deletes == 1
                else:
                    for _ in range(2):
                        try:
                            adapter.delete_repository("fixture-admin", name, original["id"])
                        except ForgejoError:
                            pass
                        else:
                            raise AssertionError("Adapter accepted a present or replaced repository")
                    assert transport.deletes == 0
                    assert native.request("GET", native.path(name))["id"] == replacement[0]["id"]
                if mode != "replace":
                    moved = native.request("GET", f"/repositories/{original['id']}")
                    assert moved["name"] == (name + "-moved" if mode == "rename" else name)
                    assert moved["owner"]["login"] == ("fixture-admin" if mode == "rename" else "fixture-target")
            checks.append(f"{'negative_control_deleted_replacement' if negative else 'adapter_preserved_replacement'}_"
                          + mode)

    name = "missing-path-moved-id"
    original = native.repo(name)
    native.request("PATCH", native.path(name), json={"name": name + "-moved"})
    adapter = Forgejo(settings, native.client)
    try:
        adapter.delete_repository("fixture-admin", name, original["id"])
    except ForgejoError:
        pass
    else:
        raise AssertionError("Path absence concealed a moved immutable ID")
    checks.append("missing_path_present_id_blocks_completion")

    name = "lost-reply"
    original = native.repo(name)
    transport = RaceTransport("never", lambda: None, drop_reply=True)
    with httpx.Client(base_url=native.url + "/api/v1", auth=native.client.auth,
                      transport=transport, timeout=15, trust_env=False) as client:
        try:
            client.delete(native.path(name))
        except httpx.ReadError:
            pass
        else:
            raise AssertionError("Lost reply was not injected")
    # Simulates separately completed backend removal with an uncertain RPC reply.
    # Reconciliation uses both native path and immutable-ID absence, never RPC success.
    try:
        adapter.delete_repository("fixture-admin", name, original["id"])
    except ForgejoError as error:
        assert "physical cleanup" in str(error)
    else:
        raise AssertionError("Metadata absence discharged an unverified physical cleanup obligation")
    checks.append("lost_delete_reply_and_immutable_id_absence_keep_physical_cleanup_pending")

    first, second = native.repo("lfs-first"), native.repo("lfs-second")
    shared = b"Synthetic shared LFS object for qualification 55\n"
    unique = b"Synthetic unique LFS object for qualification 55\n"
    shared_oid = native.lfs("lfs-first", shared)
    unique_oid = native.lfs("lfs-first", unique)
    native.lfs("lfs-second", shared)
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{shared_oid}\nsize {len(shared)}\n"
    native.request("POST", native.path("lfs-second") + "/contents/shared.bin", expected=201,
                   json={"content": base64.b64encode(pointer.encode()).decode(), "message": "Synthetic LFS pointer"})
    assert native.associations(shared_oid) == [(first["id"],), (second["id"],)]
    assert native.associations(unique_oid) == [(first["id"],)]
    assert native.object_path(shared_oid).read_bytes() == shared
    assert native.object_path(unique_oid).read_bytes() == unique
    checks.append("native_lfs_shared_physical_object_has_two_repository_associations")
    native.stop()
    native.command("doctor", "check", "--run", "gc-lfs", "--fix")
    assert native.associations(shared_oid) == [(first["id"],), (second["id"],)]
    assert native.associations(unique_oid) == [(first["id"],)]
    assert native.object_path(shared_oid).read_bytes() == shared
    assert native.object_path(unique_oid).read_bytes() == unique
    checks.append("default_gc_lfs_retains_fresh_unreferenced_upload_and_shared_pointer")
    native.start()
    native.request("DELETE", native.path("lfs-first"), expected=204)
    assert native.associations(shared_oid) == [(second["id"],)]
    assert native.associations(unique_oid) == []
    assert not native.object_path(unique_oid).exists()
    assert native.object_path(shared_oid).read_bytes() == shared
    assert native.lfs("lfs-second", shared, "download") == shared
    assert not (native.root / "repositories/fixture-admin/lfs-first.git").exists()
    checks.append("repository_delete_removes_unique_lfs_preserves_shared_lfs_and_neighbor_download")
    native.request("DELETE", native.path("lfs-second"), expected=204)
    assert native.associations(shared_oid) == []
    assert not native.object_path(shared_oid).exists()
    checks.append("last_repository_delete_removes_shared_physical_object")

    failed = native.repo("lfs-delete-failure")
    retained = b"Synthetic LFS physical deletion failure 55\n"
    retained_oid = native.lfs("lfs-delete-failure", retained)
    retained_path = native.object_path(retained_oid)
    retained_path.parent.chmod(0o500)
    try:
        # File removal fails after metadata commits. Native API still reports 204.
        native.request("DELETE", native.path("lfs-delete-failure"), expected=204)
        assert native.client.get(f"/repositories/{failed['id']}").status_code == 404
        assert native.associations(retained_oid) == []
        assert retained_path.read_bytes() == retained
        with sqlite3.connect(f"file:{native.root}/forgejo.db?mode=ro", uri=True) as connection:
            assert connection.execute("SELECT count(*) FROM notice WHERE description LIKE ?",
                                      ("Delete orphaned LFS file%",)).fetchone()[0] > 0
        checks.append("delete_204_and_id_404_can_leave_physical_lfs_with_failure_notice")
        try:
            adapter.delete_repository("fixture-admin", "lfs-delete-failure", failed["id"])
        except ForgejoError as error:
            assert "physical cleanup" in str(error)
        else:
            raise AssertionError("Physical LFS failure must retain the Hub purge obligation")
        checks.append("adapter_keeps_native_physical_failure_pending_after_metadata_removal")
        native.stop()
        # Even the supported repair command can report success after failed unlink.
        native.command("doctor", "check", "--run", "storage-lfs", "--fix")
        assert retained_path.read_bytes() == retained
        checks.append("storage_lfs_fix_exit_zero_does_not_prove_physical_removal")
    finally:
        retained_path.parent.chmod(0o700)
    native.command("doctor", "check", "--run", "storage-lfs")
    assert retained_path.read_bytes() == retained
    native.command("doctor", "check", "--run", "storage-lfs", "--fix")
    assert not retained_path.exists()
    checks.append("fenced_storage_lfs_dry_run_preserves_then_fix_reclaims_orphan")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forgejo-binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Qualification requires Python assertions enabled")
    if os.name != "posix" or os.geteuid() == 0:
        parser.error("Run as an ordinary Unix user so file-mode failure injection is effective")
    binary = args.forgejo_binary.resolve(strict=True)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    if digest != args.binary_sha256:
        parser.error("Forgejo binary SHA-256 does not match")
    version = subprocess.check_output([str(binary), "--version"], text=True, timeout=15).strip()
    if not version.startswith("forgejo version 17.0.0"):
        parser.error("This qualification targets Forgejo 17.0.0")
    receipt = {"schema": 1, "forgejo_version": version, "binary_sha256": digest, "checks": [],
               "scope": "disposable loopback native Forgejo; synthetic content; local filesystem and SQLite",
               "automatic_backend_delete_enabled": False,
               "adapter_sha256": hashlib.sha256(Path(forgejo_module.__file__).read_bytes()).hexdigest(),
               "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               "status": "failed"}
    try:
        with tempfile.TemporaryDirectory(prefix="wiki-hub-native-forgejo-") as directory:
            native = NativeForgejo(binary, Path(directory))
            try:
                qualify(native, receipt["checks"])
            finally:
                native.close()
        receipt["status"] = "passed"
    finally:
        args.receipt.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
