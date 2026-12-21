"""The Samba account agent applies desired device and hosted session accounts with ordinary tools."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[1] / "examples" / "drive" / "drive-agent.sh"
pytestmark = pytest.mark.skipif(not shutil.which("sh") or os.name == "nt", reason="POSIX shell required")

# Each fake mirrors the BusyBox/Samba command line the agent uses and records it.
FAKES = {
    "addgroup": """
        args = sys.argv[1:]
        lines = read(GROUP)
        if args[0] == "-g":
            lines.append(f"{args[2]}:x:{args[1]}:")
        else:
            user, group = args
            for i, line in enumerate(lines):
                name, x, gid, members = line.split(":")
                if name == group:
                    members = ",".join([m for m in members.split(",") if m] + [user])
                    lines[i] = ":".join((name, x, gid, members))
        write(GROUP, lines)
    """,
    "adduser": """
        args = sys.argv[1:]
        uid, group, name = args[args.index("-u") + 1], args[args.index("-G") + 1], args[-1]
        gid = next(line.split(":")[2] for line in read(GROUP) if line.split(":")[0] == group)
        write(PASSWD, read(PASSWD) + [f"{name}:x:{uid}:{gid}::/nonexistent:/sbin/nologin"])
    """,
    "deluser": """
        write(PASSWD, [line for line in read(PASSWD) if line.split(":")[0] != sys.argv[1]])
    """,
    "delgroup": """
        write(GROUP, [line for line in read(GROUP) if line.split(":")[0] != sys.argv[1]])
    """,
    "smbpasswd": """
        args = sys.argv[1:]
        account, entries = args[-1], {line.split(":")[0]: line for line in read(PDB)}
        if "-a" in args:
            first, second = sys.stdin.read().split("\\n")[:2]
            assert first == second
            write(SECRETS, read(SECRETS) + [f"{account}={first}"])
            entries[account] = f"{account}:1:X:HASH:[U          ]:LCT-0:"
        elif "-d" in args or "-e" in args:
            flags = "[DU         ]" if "-d" in args else "[U          ]"
            fields = entries[account].split(":")
            fields[4] = flags
            entries[account] = ":".join(fields)
        write(PDB, list(entries.values()))
    """,
    "pdbedit": """
        args = sys.argv[1:]
        if "-L" in args:
            print("\\n".join(read(PDB)))
            fail_at("PDB_LIST", PDB + ".calls", 17)
        elif "-x" in args:
            if os.environ.get("FAKE_FAIL_DELETE"):
                sys.exit(23)
            account = args[args.index("-u") + 1]
            write(PDB, [line for line in read(PDB) if line.split(":")[0] != account])
    """,
    "smbstatus": """
        if "--json" in sys.argv:
            print(os.environ.get("FAKE_LOCKS", '{"open_files":{}}'))
            sys.exit(0)
        print("Samba version 4.23.8")
        print("PID     Username     Group        Machine")
        print("-" * 40)
        for line in read(SESSIONS):
            fields = line.split()
            if "-n" in sys.argv and fields[1][:2] in ("wd", "ws") and fields[1][2:].isdigit():
                fields[1] = str((600000 if fields[1].startswith("wd") else 900000) + int(fields[1][2:]))
            print(" ".join(fields))
        fail_at("SESSION_LIST", SESSIONS + ".calls", 19)
    """,
}
PRELUDE = """\
#!{python}
import os, sys
GROUP, PASSWD = os.environ["WIKI_DRIVE_GROUP_FILE"], os.environ["WIKI_DRIVE_PASSWD_FILE"]
PDB, SESSIONS, SECRETS = os.environ["FAKE_PDB"], os.environ["FAKE_SESSIONS"], os.environ["FAKE_SECRETS"]
LOG = os.environ["FAKE_LOG"]
def read(path):
    return [line for line in open(path).read().splitlines() if line] if os.path.exists(path) else []
def write(path, lines):
    open(path, "w").write("".join(line + "\\n" for line in lines))
def fail_at(command, path, code):
    count = int(read(path)[0]) + 1 if read(path) else 1
    write(path, [str(count)])
    if str(count) == os.environ.get("FAKE_FAIL_" + command + "_AT"):
        print("SYNTHETIC_PRIVATE_COMMAND_OUTPUT", file=sys.stderr)
        sys.exit(code)
open(LOG, "a").write(" ".join([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
"""


def fake_samba(root, control):
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    for name, body in FAKES.items():
        path = bin_dir / name
        path.write_text(PRELUDE.format(python=sys.executable) + textwrap.dedent(body))
        path.chmod(0o755)
    files = {name: root / name for name in ("group", "passwd", "pdb", "sessions", "secrets", "log")}
    files["group"].write_text("root:x:0:\n")
    files["passwd"].write_text("root:x:0:0::/root:/bin/sh\nalice:x:1001:1002::/home/alice:/sbin/nologin\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "WIKI_DRIVE_CONTROL": str(control),
           "WIKI_DRIVE_SMB_CONF": str(root / "smb.conf"), "WIKI_DRIVE_GROUP_FILE": str(files["group"]),
           "WIKI_DRIVE_PASSWD_FILE": str(files["passwd"]), "FAKE_PDB": str(files["pdb"]),
           "FAKE_SESSIONS": str(files["sessions"]), "FAKE_SECRETS": str(files["secrets"]),
           "FAKE_LOG": str(files["log"]), "TMPDIR": str(root)}

    def run(**extra):
        return subprocess.run(["sh", str(AGENT), "once"], env={**env, **extra}, capture_output=True, text=True,
                              timeout=30)

    return files, run


@pytest.mark.skipif(not shutil.which("jq"), reason="the v3 agent needs jq")
def test_agent_reports_only_relative_drive_locks(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    _, run = fake_samba(tmp_path, control)
    locks = {"open_files": {
        "first": {"service_path": "/shares/views/wp1", "filename": "./demo/raw/report.pdf", "fileid": {"inode": 42}},
        "second": {"service_path": "/shares/sessions/wr2/demo", "filename": "output/chart.xlsx",
                   "fileid": {"inode": 43}},
        "third": {"service_path": "/unrelated", "filename": "private-name"},
    }}
    assert run(FAKE_LOCKS=json.dumps(locks)).returncode == 0
    report = control / "open-files.json"
    assert json.loads(report.read_text()) == {"contract": "drive-agent/3", "files": [
        {"view": "wp1", "path": "demo/raw/report.pdf", "inode": 42},
        {"view": "wr2", "path": "demo/output/chart.xlsx", "inode": 43},
    ]}
    assert run(FAKE_LOCKS="{}").returncode == 0
    assert not report.exists()


@pytest.fixture
def host(tmp_path):
    control = tmp_path / "control"
    (control / "secrets").mkdir(parents=True)
    return (control, *fake_samba(tmp_path, control))


def desired(control, generation, *lines):
    (control / "accounts.tsv").write_text("\n".join([f"generation\t{generation}", *lines]) + "\n")


def observed(control):
    rows = [line.split("\t") for line in (control / "observed.tsv").read_text().splitlines()]
    assert rows[1] == ["agent", "drive-agent/3", hashlib.sha256(AGENT.read_bytes()).hexdigest()]
    return rows[0][1], {row[1]: row[2:] for row in rows[2:]}


def kinds(control):
    return {row.split("\t")[1]: row.split("\t")[0]
            for row in (control / "observed.tsv").read_text().splitlines()[2:]}


def test_creates_accounts_imports_one_time_password_and_reports(host):
    control, files, run = host
    desired(control, 3, "person\t700001\twp1", "device\t600001\twd1\t700001\tactive")
    (control / "secrets" / "wd1").write_text("A" * 43 + "\n")
    result = run()
    assert result.returncode == 0, result.stderr
    assert "wd1=" + "A" * 43 in files["secrets"].read_text()
    assert not (control / "secrets" / "wd1").exists()
    assert "wd1:x:600001:700001:" in files["passwd"].read_text()
    groups = files["group"].read_text()
    assert "wikidrive:x:699999:wd1" in groups and "wp1:x:700001:" in groups
    assert observed(control) == ("3", {"wd1": ["1", "1", "0"]})
    assert "alice:x:1001" in files["passwd"].read_text()


def test_disables_and_removes_devices_but_keeps_live_sessions_pending(host):
    control, files, run = host
    desired(control, 1, "person\t700001\twp1", "device\t600001\twd1\t700001\tactive",
            "device\t600002\twd2\t700001\tactive")
    for account in ("wd1", "wd2"):
        (control / "secrets" / account).write_text("B" * 43 + "\n")
    assert run().returncode == 0
    sessions = [subprocess.Popen(["sleep", "60"]) for _ in range(2)]
    try:
        files["sessions"].write_text(f"{sessions[0].pid}  wd1  wp1  192.0.2.10\n"
                                     f"{sessions[1].pid}  wd2  wp1  192.0.2.11\n")
        assert observed(control)[1]["wd1"][2] == "0"
        desired(control, 2, "person\t700001\twp1", "device\t600001\twd1\t700001\tdisabled")
        late = subprocess.Popen(["sleep", "60"])
        sessions.append(late)
        # A session for an account that is already unknown still blocks completion.
        files["sessions"].write_text(files["sessions"].read_text() + f"{late.pid}  wd7  wp1  192.0.2.12\n")
        result = run()
        assert result.returncode == 0, result.stderr
        assert all(process.poll() is None for process in sessions)
        assert "wd2" not in files["pdb"].read_text() and "wd2:" not in files["passwd"].read_text()
        assert "[DU" in files["pdb"].read_text()
        generation, devices = observed(control)
        assert generation == "2" and devices == {
            "wd1": ["1", "0", "1"], "wd2": ["0", "0", "1"], "wd7": ["0", "0", "1"]}
    finally:
        for process in sessions:
            process.kill()
    desired(control, 3)
    files["sessions"].write_text("")
    assert run().returncode == 0
    assert observed(control) == ("3", {})
    assert "wp1" not in files["group"].read_text() and "alice:x:1001" in files["passwd"].read_text()


def test_rejects_malformed_and_unlisted_entries(host):
    control, files, run = host
    desired(control, 4, "person\t1002\talice", "device\t1001\talice\t1002\tactive",
            "device\t600001\twd1;reboot\t700001\tactive", "person\t700001\twp1",
            "device\t600001\twd1\t700001\tactive")
    (control / "secrets" / "wd1").write_text("short\n")
    (control / "secrets" / "wd9").write_text("C" * 43 + "\n")
    result = run()
    assert result.returncode == 0, result.stderr
    log = files["log"].read_text()
    assert "alice" not in [line.split()[-1] for line in log.splitlines()] and "reboot" not in log
    assert not files["secrets"].exists()
    assert not (control / "secrets" / "wd1").exists()
    # A secret for an account that is not yet listed is kept for the application.
    assert (control / "secrets" / "wd9").exists()
    assert observed(control) == ("4", {})


def test_reports_previous_generation_when_an_account_cannot_be_applied(host):
    control, files, run = host
    files["passwd"].write_text(files["passwd"].read_text() + "wd1:x:600001:12::/x:/sbin/nologin\n")
    desired(control, 5, "person\t700001\twp1", "device\t600001\twd1\t700001\tactive")
    result = run()
    assert result.returncode != 0
    assert "unexpected IDs" in result.stderr
    assert observed(control)[0] == "-1"


def test_reports_go_to_a_separate_directory_without_following_links(host, tmp_path):
    control, files, run = host
    observed_dir = tmp_path / "observed"
    observed_dir.mkdir()
    target = tmp_path / "protected"
    target.write_text("unchanged\n")
    (observed_dir / "observed.tsv").symlink_to(target)
    desired(control, 1)
    result = run(WIKI_DRIVE_OBSERVED_DIR=str(observed_dir))
    assert result.returncode == 0, result.stderr
    assert target.read_text() == "unchanged\n"
    assert not (observed_dir / "observed.tsv").is_symlink()
    assert (observed_dir / "observed.tsv").read_text().startswith("generation\t1")


@pytest.mark.parametrize("previous_report", [False, True])
@pytest.mark.parametrize("command,call,code", [
    ("PDB_LIST", "1", 17), ("PDB_LIST", "2", 17),
    ("SESSION_LIST", "1", 19), ("SESSION_LIST", "3", 19),
])
def test_listing_failure_never_publishes_a_partial_report(host, previous_report, command, call, code):
    control, files, run = host
    desired(control, 4)
    report = control / "observed.tsv"
    previous = "generation\t3\ndevice\twd1\t1\t1\t1\n"
    if previous_report:
        report.write_text(previous)
        os.utime(report, (1, 1))
    # pdbedit may print credential material even when it ultimately fails.
    files["pdb"].write_text("ordinary:1:X:SYNTHETIC_HASH:[U          ]:LCT-0:\n")
    result = run(**{f"FAKE_FAIL_{command}_AT": call})
    assert result.returncode == code
    assert "could not list" in result.stderr
    assert "SYNTHETIC_HASH" not in result.stdout + result.stderr
    assert "SYNTHETIC_PRIVATE_COMMAND_OUTPUT" not in result.stdout + result.stderr
    if previous_report:
        assert report.read_text() == previous and report.stat().st_mtime == 1
    else:
        assert not report.exists()
    assert not list(control.glob(".observed.*"))
    assert not list(control.parent.glob("drive-agent.*"))


def test_observe_without_desired_state_propagates_listing_failure(host):
    control, _, run = host
    result = run(FAKE_FAIL_PDB_LIST_AT="1")
    assert result.returncode == 17
    assert not (control / "observed.tsv").exists()


def test_live_session_is_pending_and_retried_after_account_removal(host):
    control, files, run = host
    desired(control, 2)
    files["pdb"].write_text("wd1:1:X:HASH:[U          ]:LCT-0:\n")
    # The target remains live after account removal; no process is signalled.
    files["sessions"].write_text("2147483647 wd1 wp1 192.0.2.10\n")
    for _ in range(2):
        result = run()
        assert result.returncode == 0, result.stderr
        assert "could not disconnect wd1" in result.stderr
        assert observed(control) == ("2", {"wd1": ["0", "0", "1"]})
        assert not files["pdb"].read_text()
    files["sessions"].write_text("")
    assert run().returncode == 0
    assert observed(control) == ("2", {})


def test_failed_account_removal_does_not_advance_generation(host):
    control, files, run = host
    desired(control, 2)
    files["pdb"].write_text("wd1:1:X:HASH:[U          ]:LCT-0:\n")
    result = run(FAKE_FAIL_DELETE="1")
    assert result.returncode != 0
    assert observed(control) == ("-1", {"wd1": ["1", "1", "0"]})
    assert run().returncode == 0
    assert observed(control) == ("2", {})


@pytest.mark.parametrize("command", ["awk", "chmod", "mv"])
def test_report_publication_failure_preserves_the_last_trustworthy_report(host, command):
    control, _, run = host
    desired(control, 2)
    report = control / "observed.tsv"
    previous = "generation\t1\ndevice\twd1\t1\t1\t1\n"
    report.write_text(previous)
    os.utime(report, (1, 1))
    fake = control.parent / "bin" / command
    fake.write_text(f"#!{sys.executable}\n" + textwrap.dedent("""\
        import os, sys
        if os.path.basename(sys.argv[0]) != "awk" or any(arg.startswith("generation=") for arg in sys.argv):
            print("generation\\t2")  # A partial write must not replace the report.
            sys.exit(31)
        os.execv(os.environ["REAL_TOOL"], [os.environ["REAL_TOOL"], *sys.argv[1:]])
        """))
    fake.chmod(0o755)
    result = run(REAL_TOOL=shutil.which(command))
    assert result.returncode == 31
    assert report.read_text() == previous and report.stat().st_mtime == 1
    assert not list(control.glob(".observed.*"))


def test_failed_termination_of_a_disabled_device_is_retried(host):
    control, files, run = host
    desired(control, 2, "person\t700001\twp1", "device\t600001\twd1\t700001\tdisabled")
    files["pdb"].write_text("wd1:1:X:HASH:[U          ]:LCT-0:\n")
    files["sessions"].write_text("2147483647 wd1 wp1 192.0.2.10\n")
    result = run()
    assert result.returncode == 0 and "could not disconnect wd1" in result.stderr
    assert observed(control) == ("2", {"wd1": ["1", "0", "1"]})
    files["sessions"].write_text("")
    assert run().returncode == 0
    assert observed(control) == ("2", {"wd1": ["1", "0", "0"]})


def test_session_with_only_numeric_uid_still_blocks_revocation(host):
    control, files, run = host
    desired(control, 2)
    # Samba resolves a deleted Unix user to its numeric UID. There is no longer
    # a passdb/passwd row from which the agent can recover its account name.
    files["sessions"].write_text("2147483647 600001 700001 192.0.2.10\n")
    result = run()
    assert result.returncode == 0 and "revocation pending" in result.stderr
    assert observed(control) == ("2", {"wd1": ["0", "0", "1"]})


def test_unrelated_numeric_session_is_never_disconnected_or_reported(host):
    control, files, run = host
    desired(control, 2)
    files["sessions"].write_text("2147483647 1001 1002 192.0.2.10\n")
    assert run().returncode == 0
    assert observed(control) == ("2", {})


@pytest.mark.parametrize("other", ["alice", "wd2", "1001", "600002"])
def test_shared_transport_never_terminates_another_principal(host, other):
    control, files, run = host
    desired(control, 2)
    process = subprocess.Popen(["sleep", "60"])
    files["sessions"].write_text(f"{process.pid} wd1 wp1 192.0.2.10\n"
                                 f"{process.pid} {other} other 192.0.2.10\n")
    try:
        result = run()
        assert process.poll() is None, "a mixed-principal worker must never receive termination"
        assert result.returncode == 0
        assert "shared SMB transport" in result.stderr
        assert observed(control)[0] == "2"
        assert observed(control)[1]["wd1"] == ["0", "0", "1"]
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_exclusive_worker_snapshot_does_not_authorize_process_termination(host):
    control, files, run = host
    desired(control, 2)
    process = subprocess.Popen(["sleep", "60"])
    files["sessions"].write_text(f"{process.pid} wd1 wp1 192.0.2.10\n")
    try:
        result = run()
        assert process.poll() is None
        assert result.returncode == 0
        assert observed(control) == ("2", {"wd1": ["0", "0", "1"]})
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_principal_joining_a_worker_during_account_removal_is_not_disconnected(host):
    control, files, run = host
    desired(control, 2, "person\t700001\twp1", "device\t600002\twd2\t700001\tactive")
    process = subprocess.Popen(["sleep", "60"])
    files["pdb"].write_text("wd1:1:X:HASH:[U          ]:LCT-0:\n")
    files["sessions"].write_text(f"{process.pid} wd1 wp1 192.0.2.10\n")
    delete = control.parent / "bin" / "pdbedit"
    program = delete.read_text()
    target = 'account = args[args.index("-u") + 1]'
    assert target in program
    program = program.replace(target, target +
                              f'\n    write(SESSIONS, read(SESSIONS) + ["{process.pid} wd2 wp1 192.0.2.10"])')
    delete.write_text(program)
    try:
        result = run()
        assert process.poll() is None, "a new principal must never be terminated by a stale snapshot"
        assert result.returncode == 0
        assert "wd1:" not in files["pdb"].read_text()
        assert observed(control)[0] == "2"
        assert observed(control)[1]["wd1"] == ["0", "0", "1"]
        assert observed(control)[1]["wd2"][2] == "1"
    finally:
        process.terminate()
        process.wait(timeout=5)


HOSTED = ("contract\tdrive-agent/2", "runtime\t800007\twr7")


def test_session_accounts_use_their_runtime_group_and_never_join_the_drive_group(host):
    control, files, run = host
    desired(control, 6, *HOSTED, "person\t700001\twp1", "device\t600001\twd1\t700001\tactive",
            "session\t900012\tws12\t800007\tactive")
    for account in ("wd1", "ws12"):
        (control / "secrets" / account).write_text("D" * 43 + "\n")
    result = run()
    assert result.returncode == 0, result.stderr
    assert "ws12:x:900012:800007:" in files["passwd"].read_text()
    groups = {line.split(":")[0]: line.split(":") for line in files["group"].read_text().splitlines()}
    assert groups["wr7"][2] == "800007" and groups["wikisessions"][2:] == ["799999", "ws12"]
    assert "ws12" not in groups["wikidrive"][3].split(",") and "wd1" not in groups["wikisessions"][3].split(",")
    assert not (control / "secrets" / "ws12").exists() and "ws12=" + "D" * 43 in files["secrets"].read_text()
    assert observed(control) == ("6", {"wd1": ["1", "1", "0"], "ws12": ["1", "1", "0"]})
    assert kinds(control) == {"wd1": "device", "ws12": "session"}


def test_session_lines_need_a_listed_runtime_and_matching_numbers(host):
    control, files, run = host
    desired(control, 2, *HOSTED, "runtime\t800008\twr9", "session\t900013\tws14\t800007\tactive",
            "session\t900015\tws15\t800008\tactive", "session\t600016\tws16\t800007\tactive")
    result = run()
    assert result.returncode == 0, result.stderr
    assert "ws1" not in files["passwd"].read_text() and "wr9" not in files["group"].read_text()
    assert observed(control) == ("2", {})


def test_an_unsupported_contract_leaves_accounts_unchanged(host):
    control, files, run = host
    desired(control, 3, "contract\tdrive-agent/4", "runtime\t800007\twr7",
            "session\t900012\tws12\t800007\tactive")
    result = run()
    assert result.returncode != 0 and "unsupported contract" in result.stderr
    assert "ws12" not in files["passwd"].read_text() and "wr7" not in files["group"].read_text()
    assert observed(control) == ("-1", {})


def test_a_session_account_already_in_the_drive_group_is_refused(host):
    control, files, run = host
    files["passwd"].write_text(files["passwd"].read_text() + "ws12:x:900012:800007::/x:/sbin/nologin\n")
    files["group"].write_text("root:x:0:\nwikidrive:x:699999:ws12\nwr7:x:800007:\n")
    desired(control, 4, *HOSTED, "session\t900012\tws12\t800007\tactive")
    result = run()
    assert result.returncode != 0 and "belongs to wikidrive" in result.stderr
    assert observed(control)[0] == "-1"


def test_a_removed_session_account_with_a_live_numeric_session_stays_reported(host):
    control, files, run = host
    desired(control, 1, *HOSTED, "session\t900012\tws12\t800007\tactive")
    (control / "secrets" / "ws12").write_text("E" * 43 + "\n")
    assert run().returncode == 0
    process = subprocess.Popen(["sleep", "60"])
    try:
        files["sessions"].write_text(f"{process.pid} ws12 wr7 192.0.2.20\n")
        desired(control, 2, "contract\tdrive-agent/2")
        result = run()
        assert result.returncode == 0 and "could not disconnect ws12" in result.stderr
        assert process.poll() is None, "the agent never signals an SMB worker"
        assert "ws12" not in files["pdb"].read_text() and "ws12:" not in files["passwd"].read_text()
        assert observed(control) == ("2", {"ws12": ["0", "0", "1"]})
        assert kinds(control) == {"ws12": "session"}
    finally:
        process.kill()
        process.wait(timeout=5)
    files["sessions"].write_text("")
    assert run().returncode == 0
    assert observed(control) == ("2", {}) and "wr7" not in files["group"].read_text()


def test_a_lingering_session_keeps_only_its_own_revocation_pending(host):
    control, files, run = host
    desired(control, 1, *HOSTED, "person\t700001\twp1", "session\t900012\tws12\t800007\tactive")
    (control / "secrets" / "ws12").write_text("E" * 43 + "\n")
    assert run().returncode == 0
    process = subprocess.Popen(["sleep", "60"])
    try:
        files["sessions"].write_text(f"{process.pid} ws12 wr7 192.0.2.20\n")
        desired(control, 2, *HOSTED, "person\t700001\twp1", "session\t900013\tws13\t800007\tactive",
                "device\t600001\twd1\t700001\tactive")
        for account in ("ws13", "wd1"):
            (control / "secrets" / account).write_text("F" * 43 + "\n")
        result = run()
        assert result.returncode == 0, result.stderr
        assert "could not disconnect ws12" in result.stderr and "revocation pending" in result.stderr
        assert process.poll() is None, "the agent never signals an SMB worker"
        assert observed(control) == ("2", {"ws12": ["0", "0", "1"], "ws13": ["1", "1", "0"],
                                           "wd1": ["1", "1", "0"]})
        files["passwd"].write_text(files["passwd"].read_text() + "wd2:x:600002:12::/x:/sbin/nologin\n")
        desired(control, 3, *HOSTED, "person\t700001\twp1", "session\t900013\tws13\t800007\tactive",
                "device\t600001\twd1\t700001\tactive", "device\t600002\twd2\t700001\tactive")
        result = run()
        assert result.returncode != 0 and "unexpected IDs" in result.stderr
        assert observed(control)[0] == "-1"
    finally:
        process.kill()
        process.wait(timeout=5)

def test_an_agent_that_cannot_hash_itself_does_not_report(host, tmp_path):
    control, _, run = host
    desired(control, 1)
    fake = control.parent / "bin" / "sha256sum"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    result = run()
    assert result.returncode != 0 and "cannot hash" in result.stderr
    assert not (control / "observed.tsv").exists()
