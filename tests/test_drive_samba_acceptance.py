"""Opt-in acceptance with real Samba, never a container-engine client.

Run only this file with ``WIKI_TEST_SAMBA_ISOLATED=1 python -m pytest`` as
PID 1/root in a disposable container with no network except loopback, no host
credentials/sockets, and BusyBox account tools, Samba, smbclient and the project's
test dependencies installed. Do not use an init wrapper or pytest workers.
The test creates Unix accounts in that container; ordinary test runs skip it.
"""
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from test_drive_agent import AGENT, desired, observed

pytestmark = pytest.mark.skipif(os.environ.get("WIKI_TEST_SAMBA_ISOLATED") != "1",
                                reason="requires an explicitly isolated disposable Samba test container")


def until(check, message):
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, message
        time.sleep(0.05)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def assert_authentication_refused(result):
    """Transport/share errors do not prove the server rejected credentials."""
    assert result.returncode != 0, "Samba accepted the revoked password"
    assert re.search(rb"(?:^|\n)session setup failed: NT_STATUS_(?:LOGON_FAILURE|NO_SUCH_USER|ACCOUNT_DISABLED)\s*$",
                     result.stdout + b"\n" + result.stderr), "expected an authentication-specific refusal"


def test_real_samba_revocation_waits_for_client_close_and_refuses_old_password():
    # Refuse execution in the developer's host or a shared service container.
    assert os.getpid() == 1 and os.geteuid() == 0, "requires root pytest as disposable container PID 1"
    assert {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}, "requires loopback-only networking"
    assert {p.name for p in Path("/proc").iterdir() if p.name.isdigit()} == {"1"}, "requires a fresh container"
    for path in ("/var/run/docker.sock", "/run/podman/podman.sock", "/run/containerd/containerd.sock"):
        assert not Path(path).exists(), "container-engine sockets must not be mounted"
    for command in ("sh", "smbd", "smbclient", "pdbedit", "smbstatus", "smbpasswd", "adduser", "addgroup"):
        assert shutil.which(command), f"isolated test image requires {command}"
    help_result = subprocess.run(["adduser", "--help"], capture_output=True, timeout=5)
    assert b"BusyBox" in help_result.stdout + help_result.stderr, "requires BusyBox account tools"
    for path in ("/etc/passwd", "/etc/group"):
        assert not any(line.split(":")[0].startswith(("wd", "wp", "wikidrive"))
                       for line in Path(path).read_text().splitlines()), "requires unused test identities"

    with tempfile.TemporaryDirectory(prefix="wiki-drive-samba-", dir="/tmp") as directory:
        root = Path(directory)
        root.chmod(0o755)
        control, reports, share = root / "control", root / "reports", root / "share"
        (control / "secrets").mkdir(parents=True)
        reports.mkdir()
        share.mkdir(mode=0o755)
        (share / "marker.txt").write_text("synthetic wiki page\n")
        for name in ("private", "state", "lock", "cache", "pid"):
            (root / name).mkdir()
        config = root / "smb.conf"
        config.write_text(f"""[global]
    server role = standalone server
    security = user
    map to guest = Never
    netbios name = DRIVETEST
    interfaces = 127.0.0.1
    bind interfaces only = yes
    smb ports = 1445
    server min protocol = SMB3_11
    server smb encrypt = required
    disable netbios = yes
    load printers = no
    disable spoolss = yes
    printing = bsd
    printcap name = /dev/null
    passdb backend = tdbsam
    private dir = {root / 'private'}
    state directory = {root / 'state'}
    lock directory = {root / 'lock'}
    cache directory = {root / 'cache'}
    pid directory = {root / 'pid'}
    log file = /dev/null
[wikis]
    path = {share}
    valid users = @wikidrive
    read only = yes
""")
        env = {"PATH": os.environ["PATH"], "TMPDIR": str(root), "WIKI_DRIVE_CONTROL": str(control),
               "WIKI_DRIVE_OBSERVED_DIR": str(reports), "WIKI_DRIVE_SMB_CONF": str(config)}
        password = "synthetic-isolated-password-123456"
        (control / "secrets" / "wd1").write_text(password + "\n")
        (control / "secrets" / "wd2").write_text(password + "\n")
        authentication = root / "authentication"
        authentication.write_text(f"username = wd1\npassword = {password}\n")
        authentication.chmod(0o600)
        survivor_auth = root / "survivor-authentication"
        survivor_auth.write_text(f"username = wd2\npassword = {password}\n")
        survivor_auth.chmod(0o600)
        desired(control, 1, "person\t700001\twp1", "person\t700002\twp2",
                "device\t600001\twd1\t700001\tactive", "device\t600002\twd2\t700002\tactive")
        server = subprocess.Popen(["smbd", "--foreground", "--no-process-group", "-s", str(config)],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        client = survivor = None
        try:
            def listening():
                assert server.poll() is None, "isolated Samba exited during startup"
                try:
                    with socket.create_connection(("127.0.0.1", 1445), timeout=0.2):
                        return True
                except OSError:
                    return False

            until(listening, "isolated Samba did not listen")
            result = subprocess.run(["sh", str(AGENT), "once"], env=env, capture_output=True, timeout=10)
            assert result.returncode == 0, "initial synthetic account apply failed"
            assert observed(reports) == ("1", {"wd1": ["1", "1", "0"], "wd2": ["1", "1", "0"]})
            client_args = ["smbclient", "//127.0.0.1/wikis", "-p", "1445", "-m", "SMB3_11",
                           "-A", str(authentication)]
            client = subprocess.Popen(client_args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, env=env, text=True)
            survivor_args = [*client_args[:-1], str(survivor_auth)]
            survivor = subprocess.Popen(survivor_args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, env=env, text=True)
            before = root / "before"
            survivor_before, survivor_after = root / "survivor-before", root / "survivor-after"
            client.stdin.write(f"get marker.txt {before}\n")
            client.stdin.flush()
            survivor.stdin.write(f"get marker.txt {survivor_before}\n")
            survivor.stdin.flush()
            until(before.exists, "held synthetic SMB connection could not read the share")
            until(survivor_before.exists, "other principal could not access the share before revocation")
            assert before.read_text() == "synthetic wiki page\n"
            result = subprocess.run(["sh", str(AGENT), "once"], env=env, capture_output=True, timeout=10)
            assert result.returncode == 0 and observed(reports)[1]["wd1"][2] == "1"
            desired(control, 2, "person\t700002\twp2", "device\t600002\twd2\t700002\tactive")
            pending = subprocess.run(["sh", str(AGENT), "once"], env=env, capture_output=True, timeout=10)
            assert pending.returncode == 0 and observed(reports)[0] == "2"
            assert observed(reports)[1]["wd1"] == ["0", "0", "1"]
            assert listening(), "pending revocation must not stop Samba"
            refused = subprocess.run([*client_args, "-c", "ls"], env=env, capture_output=True, timeout=10)
            assert_authentication_refused(refused)
            # Completion is deliberately withheld until this client closes its
            # own connection; the agent never signals an authenticated worker.
            client.stdin.write("quit\n")
            client.stdin.flush()
            client.stdin.close()
            client.wait(timeout=5)

            def revoked():
                subprocess.run(["sh", str(AGENT), "once"], env=env, capture_output=True, timeout=10)
                generation, devices = observed(reports)
                return generation == "2" and "wd1" not in devices and devices.get("wd2") == ["1", "1", "1"]

            until(revoked, "Samba never confirmed both account and session removal")
            assert listening(), "Samba must remain available after revocation"
            survivor.stdin.write(f"get marker.txt {survivor_after}\n")
            survivor.stdin.flush()
            until(survivor_after.exists, "another principal's held connection was disrupted")
            assert survivor_after.read_text() == "synthetic wiki page\n"
            refused = subprocess.run([*client_args, "-c", "ls"], env=env, capture_output=True, timeout=10)
            assert_authentication_refused(refused)
            assert listening(), "Samba must remain available after the authentication refusal"
            accepted = subprocess.run([*survivor_args, "-c", "ls"], env=env, capture_output=True, timeout=10)
            assert accepted.returncode == 0, "another valid account must still authenticate"
        finally:
            if client:
                stop(client)
            if survivor:
                stop(survivor)
            stop(server)
