"""Opt-in qualification against real Samba, with no host mounts or published ports.

See docs/testing-samba.md. Explicit enablement requires all dependencies; it
never turns a missing daemon, missing image or failed login into a passing skip.
"""

import contextlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "examples/drive/drive-agent.sh"
IMMUTABLE_IMAGE = re.compile(r"(?:[^\s]+@)?sha256:[0-9a-f]{64}\Z")
PROBE = "Synthetic retained-session qualification.\n"
BOOTSTRAP = """\
set -eu
for command in smbd smbclient smbstatus smbpasswd pdbedit adduser addgroup deluser delgroup jq; do
    command -v "$command" >/dev/null
done
mkdir -p /state/control/secrets /state/observed /state/private /state/locks \
    /state/cache /state/run /state/state /data /hub-source /hub-state /shares
chmod 0700 /state/control/secrets /state/private
addgroup -g 5000 hub
adduser -D -H -u 5000 -G hub hub
chown 5000:5000 /hub-state /shares
printf 'Synthetic retained-session qualification.\n' > /data/probe.txt
chmod 0444 /data/probe.txt
"""
GLOBAL = """
    private dir = /state/private
    lock directory = /state/locks
    cache directory = /state/cache
    state directory = /state/state
    pid directory = /state/run
    log file = /state/log.%m
    interfaces = 127.0.0.1
    bind interfaces only = yes
"""
QUALIFICATION = """
[qualification]
    path = /data
    read only = yes
    valid users = @wikidrive
"""


def assert_authentication_refused(result):
    """Require a session-authentication refusal, never a transport/share error."""
    assert result.returncode != 0, "the revoked password still authenticates"
    assert re.search(r"(?:^|\n)session setup failed: NT_STATUS_(?:LOGON_FAILURE|NO_SUCH_USER|ACCOUNT_DISABLED)\s*$",
                     result.stdout + "\n" + result.stderr), "expected an authentication-specific refusal"


class Samba:
    def __init__(self, engine, name):
        self.engine = engine
        self.name = name
        self.clients = []

    def run(self, *args, input=None, check=True, user=None, timeout=30):
        identity = ["--user", user] if user else []
        result = subprocess.run(
            [self.engine, "exec", "-i", *identity, self.name, *args],
            input=input, capture_output=True, text=True, timeout=timeout,
        )
        if check:
            assert result.returncode == 0, result.stderr or result.stdout
        return result

    def load_hub(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            archive.add(ROOT / "src/wiki_hub", arcname="src/wiki_hub",
                        filter=lambda entry: None if "__pycache__" in entry.name else entry)
            for name in ("conftest.py", "test_drive.py", "samba_hub_probe.py"):
                archive.add(ROOT / "tests" / name, arcname="tests/" + name)
        subprocess.run([self.engine, "exec", "-i", self.name, "tar", "-xf", "-", "-C", "/hub-source"],
                       input=stream.getvalue(), check=True, timeout=30)
        self.run("chmod", "-R", "a+rX", "/hub-source")

    def hub(self, phase):
        return self.run("env", "HOME=/hub-state", "PYTHONDONTWRITEBYTECODE=1", "PYTHONPATH=/hub-source/src",
                        "python3", "/hub-source/tests/samba_hub_probe.py", phase, user="5000:5000", timeout=120)

    def write(self, path, value):
        # Paths are controlled by this test. Passwords travel only on stdin,
        # never in process arguments, captured client output or assertion text.
        self.run("sh", "-c", 'umask 077; cat > "$1"', "sh", path, input=value)

    def desired(self, generation, accounts):
        rows = [f"generation\t{generation}", "person\t700001\twp1"]
        rows.extend(f"device\t{uid}\t{account}\t700001\tactive" for uid, account in accounts)
        self.write("/state/control/accounts.tsv", "\n".join(rows) + "\n")

    def apply(self, *, check=True):
        return self.run(
            "env", "WIKI_DRIVE_CONTROL=/state/control",
            "WIKI_DRIVE_OBSERVED_DIR=/state/observed",
            "WIKI_DRIVE_SMB_CONF=/state/smb.conf", "sh", "/state/drive-agent.sh", "once", check=check,
        )

    def sessions(self):
        # Numeric identities remain recognizable after Unix account deletion.
        result = self.run("smbstatus", "-s", "/state/smb.conf", "-b", "-n")
        rows = [line.split() for line in result.stdout.splitlines()]
        names = {"600001": "wd1", "600002": "wd2"}
        return {row[0]: names.get(row[1], row[1]) for row in rows if len(row) >= 2 and row[0].isdigit()}

    def client_args(self, account):
        return [
            "smbclient", "//127.0.0.1/qualification", "-A", f"/state/auth-{account}",
            "-m", "SMB3_11", "--client-protection=encrypt", "--use-kerberos=off",
        ]

    def drive_args(self, account):
        args = self.client_args(account)
        args[1] = "//127.0.0.1/wikis"
        return args

    def drive(self, account, commands, *, check=True):
        return self.run(*self.drive_args(account), "-c", commands, check=check)

    def client(self, account):
        # The stdin command reader supports synchronous shell escapes; -c does
        # not. A regular file also avoids Docker pipe EOF/readline differences.
        for phase in ("read", "quit"):
            self.write(f"/state/wait-{account}-{phase}",
                       f"touch /state/entered-{account}-{phase}\n"
                       f"while [ ! -f /state/release-{account}-{phase} ]; do sleep 0.1; done\n")
        commands = (f"get probe.txt /state/{account}-before\n"
                    f"! /bin/sh /state/wait-{account}-read\n"
                    f"get probe.txt /state/{account}-after\n"
                    f"! /bin/sh /state/wait-{account}-quit\nquit\n")
        self.write(f"/state/commands-{account}", commands)
        process = subprocess.Popen(
            [self.engine, "exec", self.name, "sh", "-c",
             'commands=$1; shift; export CLI_NO_READLINE=1; exec "$@" < "$commands"',
             "sh", f"/state/commands-{account}", *self.client_args(account)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        process.account = account
        self.clients.append(process)
        return process

    def release(self, client, phase="read"):
        self.write(f"/state/release-{client.account}-{phase}", "ready\n")

    def read_complete(self, path):
        result = self.run("cat", path, check=False)
        return result.returncode == 0 and result.stdout == PROBE

    def wait(self, predicate, reason, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.1)
        pytest.fail(reason)

    def close(self):
        for client in self.clients:
            if client.poll() is None:
                with contextlib.suppress(Exception):
                    self.release(client)
                    self.release(client, "quit")
            if client.stdin:
                with contextlib.suppress(OSError):
                    client.stdin.close()
            if client.poll() is None:
                client.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                client.wait(timeout=5)
            if client.poll() is None:
                client.kill()
                client.wait(timeout=5)


@pytest.fixture
def real_samba():
    if os.environ.get("WIKI_SAMBA_INTEGRATION") != "1":
        pytest.skip("real Samba qualification is opt-in; see docs/testing-samba.md")
    engine = shutil.which(os.environ.get("WIKI_SAMBA_TEST_ENGINE", "docker"))
    assert engine, "the explicitly enabled Samba qualification requires Docker or Podman"
    image = os.environ.get("WIKI_SAMBA_TEST_IMAGE", "")
    assert IMMUTABLE_IMAGE.fullmatch(image), "WIKI_SAMBA_TEST_IMAGE must be a digest or local sha256 image ID"
    inspected = subprocess.run([engine, "image", "inspect", image], capture_output=True, timeout=30)
    assert inspected.returncode == 0, "the immutable qualification image must already be loaded locally"
    name = "wiki-samba-qualification-" + uuid.uuid4().hex
    samba = Samba(engine, name)
    try:
        started = subprocess.run(
            [engine, "run", "--detach", "--pull=never", "--network=none", "--no-healthcheck", "--name", name,
             "--entrypoint", "/bin/sh", image, "-c", "while :; do sleep 3600; done"],
            capture_output=True, text=True, timeout=30,
        )
        assert started.returncode == 0, started.stderr
        samba.run("sh", "-s", input=BOOTSTRAP)
        config = AGENT.with_name("smb.conf").read_text()
        samba.write("/state/smb.conf", config.replace("[global]\n", "[global]\n" + GLOBAL, 1) + QUALIFICATION)
        # Copy the exact repository agent rather than a test reimplementation.
        samba.write("/state/drive-agent.sh", AGENT.read_text())
        samba.run("smbd", "-D", "-s", "/state/smb.conf")
        samba.wait(
            lambda: samba.run("smbstatus", "-s", "/state/smb.conf", "-b", "-n", check=False).returncode == 0,
            "Samba did not initialize its real session listing",
        )
        for account in ("wd1", "wd2"):
            password = secrets.token_urlsafe(32)
            samba.write(f"/state/control/secrets/{account}", password + "\n")
            samba.write(f"/state/auth-{account}", f"username = {account}\npassword = {password}\n")
        samba.desired(1, [(600001, "wd1"), (600002, "wd2")])
        samba.apply()
        samba.wait(
            lambda: samba.run(*samba.client_args("wd2"), "-c", "ls", check=False).returncode == 0,
            "Samba did not accept a real encrypted SMB 3.1.1 login",
        )
        yield samba
    finally:
        try:
            samba.close()
        finally:
            # Images may declare anonymous volumes even without explicit mounts.
            removed = subprocess.run([engine, "rm", "--force", "--volumes", name], capture_output=True, timeout=30)
            if removed.returncode:
                inspected = subprocess.run([engine, "container", "inspect", name], capture_output=True, timeout=30)
                assert inspected.returncode and b"No such" in inspected.stderr, (
                    f"could not verify cleanup of disposable container {name}"
                )


def test_sticky_drop_and_output_boundaries(real_samba):
    samba = real_samba
    samba.load_hub()
    samba.hub("prepare")
    samba.write("/state/drop", "Synthetic new source\n")
    samba.drive("wd1", "cd starter/raw; mkdir bundle; put /state/drop pending.txt; rename pending.txt moved.txt; "
                "cd bundle; put /state/drop member.txt")
    for user, request in (
        ("wd2", "del starter/raw/moved.txt"),
        ("wd1", "del starter/raw/accepted/source.txt"),
        ("wd1", "rename starter/raw/accepted/source.txt starter/raw/accepted/renamed.txt"),
        ("wd1", "put /state/drop starter/raw/accepted/source.txt"),
        ("wd1", "put /state/drop contributor/wiki/new.md"),
        ("wd1", "put /state/drop contributor/output/new.xlsx"),
        ("wd1", "put /state/drop reader/raw/denied.txt"),
        ("wd1", "put /state/drop AGENTS.md"),
        ("wd1", "put /state/drop starter/AGENTS.md"),
    ):
        result = samba.drive(user, request, check=False)
        assert re.search(r"NT_STATUS_(ACCESS_DENIED|CANNOT_DELETE)", result.stdout + result.stderr)
    samba.drive("wd1", "put /state/drop contributor/raw/allowed.txt")
    samba.write("/state/replacement", "\x00new model\n")
    samba.drive("wd1", "cd starter/output; put /state/replacement 8A3F2B10; rename model.xlsx 1B2C3D4E; "
                "rename 8A3F2B10 model.xlsx; del 1B2C3D4E")
    samba.write("/state/new-page", "# New synthetic page\n")
    samba.drive("wd1", "cd starter/wiki; put /state/new-page editor.tmp; rename editor.tmp new.md")
    samba.apply()
    samba.hub("inspect")

    samba.write("/state/hold-open", "touch /state/opened\n"
                "while [ ! -f /state/release-wd1-read ]; do sleep 0.1; done\n")
    samba.write("/state/open-output", "open starter/output/model.xlsx\n! /bin/sh /state/hold-open\nquit\n")
    client = subprocess.Popen([samba.engine, "exec", samba.name, "sh", "-c",
                               'export CLI_NO_READLINE=1; exec "$@" < /state/open-output >/state/open-log 2>&1',
                               "sh", *samba.drive_args("wd1")], stdin=subprocess.DEVNULL)
    client.account = "wd1"
    samba.clients.append(client)
    samba.wait(lambda: samba.run("test", "-f", "/state/opened", check=False).returncode == 0,
               "SMB client did not reach the open-handle barrier", timeout=60)
    samba.apply()
    observed = json.loads(samba.run("cat", "/state/observed/open-files.json").stdout)
    assert any(entry["path"] == "starter/output/model.xlsx" for entry in observed["files"]), (
        samba.run("cat", "/state/open-log").stdout)
    samba.hub("held")
    samba.release(client)
    assert client.wait(timeout=15) == 0
    samba.apply()
    samba.hub("closed")


def test_revocation_stays_pending_until_client_closes_and_preserves_other_device(real_samba):
    samba = real_samba
    revoked = samba.client("wd1")
    retained = samba.client("wd2")
    for account in ("wd1", "wd2"):
        samba.wait(lambda a=account: samba.read_complete(f"/state/{a}-before"), "initial SMB read did not complete")
        samba.wait(lambda a=account: samba.run("test", "-f", f"/state/entered-{a}-read", check=False).returncode == 0,
                   "client did not reach its held-session barrier")

    def both_connected():
        sessions = samba.sessions()
        return len(sessions) == 2 and set(sessions.values()) == {"wd1", "wd2"}

    samba.wait(both_connected, "both live sessions were not observed")
    before = samba.sessions()
    revoked_pids = {pid for pid, account in before.items() if account == "wd1"}
    retained_pids = {pid for pid, account in before.items() if account == "wd2"}
    assert revoked_pids and retained_pids and revoked_pids.isdisjoint(retained_pids)

    def observed_device(account, *, generation="2"):
        report = samba.run("cat", "/state/observed/observed.tsv").stdout.splitlines()
        assert report[0] == f"generation\t{generation}", "account application is not current"
        rows = [line.split("\t") for line in report[1:]]
        matches = [row for row in rows if row[:2] == ["device", account]]
        assert len(matches) <= 1, "ambiguous device observation"
        if not matches:
            return {"exists": False, "enabled": False, "live": False}
        assert len(matches[0]) == 5 and all(value in ("0", "1") for value in matches[0][2:])
        return dict(zip(("exists", "enabled", "live"), (value == "1" for value in matches[0][2:]), strict=True))

    def old_login_refused():
        # A fresh survivor login plus its original held-session canary excludes
        # a dead server or general share failure masquerading as auth refusal.
        samba.run(*samba.client_args("wd2"), "-c", "get probe.txt /state/wd2-fresh")
        assert samba.read_complete("/state/wd2-fresh")
        refused = samba.run(*samba.client_args("wd1"), "-c", "ls", check=False)
        assert_authentication_refused(refused)

    samba.desired(2, [(600002, "wd2")])
    assert samba.apply(check=False).returncode == 0
    pending = observed_device("wd1")
    assert not (pending["exists"] and pending["enabled"]), "new authentication remains enabled"
    assert pending["live"], "a held session must remain visibly pending"
    sessions = samba.sessions()
    assert revoked_pids <= sessions.keys(), "the agent terminated a process-wide session"
    assert retained_pids <= sessions.keys(), "revocation terminated the unrelated original session"
    old_login_refused()

    # Revocation is pending while this client holds its session. Only the
    # client's explicit close permits subsequent account/session confirmation.
    samba.release(revoked)
    samba.release(revoked, "quit")
    revoked.wait(timeout=20)
    samba.wait(lambda: "wd1" not in samba.sessions().values(), "closed client's session remains live")
    samba.apply()
    confirmed = observed_device("wd1")
    assert not confirmed["exists"] and not confirmed["live"], "revocation is still pending after client close"
    assert retained_pids <= samba.sessions().keys(), "the unrelated original session was replaced"
    old_login_refused()
    samba.release(retained)
    samba.wait(lambda: samba.read_complete("/state/wd2-after"), "unrelated existing SMB session lost read access")
    samba.wait(lambda: samba.run("test", "-f", "/state/entered-wd2-quit", check=False).returncode == 0,
               "survivor did not remain at its final held-session barrier")
    assert retained_pids <= samba.sessions().keys()
