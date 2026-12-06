"""Revocation requires a current successful account and session observation."""
import os
import subprocess
from dataclasses import replace

import pytest
from conftest import LocalForgejo
from test_drive_agent import host, observed  # noqa: F401 - shared synthetic Samba fixture

from wiki_hub.service import Service


@pytest.mark.parametrize("row,pending,connected", [
    (None, False, False),
    ("0\t0\t0", False, False),
    ("0\t0\t1", True, True),
    ("1\t0\t0", True, False),
    ("1\t1\t1", True, True),
])
@pytest.mark.parametrize("observation", ["current", "old-generation", "stale", "missing"])
async def test_revocation_and_status_require_both_account_and_session_absence(
        settings, tmp_path, row, pending, connected, observation):
    settings = replace(settings, drive_dir=tmp_path / "drive", drive_control_dir=tmp_path / "control",
                       drive_server="files.example.test", drive_confirm_seconds=0)
    service = Service(settings, LocalForgejo(tmp_path))
    device = service.state.add_drive_device("drive-test", "owner", "Computer")
    service.state.revoke_drive_device(device["id"])
    generation = service.state.drive_generation() - int(observation == "old-generation")
    report = settings.drive_control_dir / "observed.tsv"
    if observation != "missing":
        report.write_text(f"generation\t{generation}\n" + (f"device\twd1\t{row}\n" if row else ""))
        if observation == "stale":
            os.utime(report, (1, 1))
    expected = pending or observation != "current"
    result = await service.revoke_drive_device("owner", device["id"])
    assert result == {"id": device["id"], "revoked": True, "pending": expected}
    [listed] = await service.drive_devices("owner")
    assert listed["pending"] is expected
    assert listed["connected"] is (connected and observation != "missing")
    assert service.state.drive_device(device["id"])["revoked"] == 1


@pytest.mark.parametrize("failure", ["PDB_LIST", "SESSION_LIST", "kill", "lingering-session"])
async def test_agent_failure_keeps_server_revocation_pending_until_successful_retry(
        settings, tmp_path, host, monkeypatch, failure):  # noqa: F811
    control, files, run = host
    # The fake agent's empty scaffold must not precede Hub storage ownership.
    (control / "secrets").rmdir()
    settings = replace(settings, drive_dir=tmp_path / "drive", drive_control_dir=control,
                       drive_server="files.example.test", drive_confirm_seconds=0)
    service = Service(settings, LocalForgejo(tmp_path))
    device = service.state.add_drive_device("drive-test", "owner", "Computer")
    files["pdb"].write_text("wd1:1:X:HASH:[U          ]:LCT-0:\n")
    report = control / "observed.tsv"
    previous = "generation\t1\ndevice\twd1\t1\t1\t0\n"
    report.write_text(previous)
    errors = {f"FAKE_FAIL_{failure}_AT": "2" if failure == "PDB_LIST" else "3"}
    process = subprocess.Popen(["sleep", "60"]) if failure == "lingering-session" else None
    if failure in {"kill", "lingering-session"}:
        errors = {}
        pid = process.pid if process else 2147483647
        files["sessions"].write_text(f"{pid} wd1 wp1 192.0.2.10\n")
    publish = service._publish_drive_accounts
    results = []

    async def publish_then_apply(*args, **kwargs):
        generation = await publish(*args, **kwargs)
        results.append(run(**errors))
        return generation

    monkeypatch.setattr(service, "_publish_drive_accounts", publish_then_apply)
    try:
        result = await service.revoke_drive_device("owner", device["id"])
        assert result["pending"] is True
        [listed] = await service.drive_devices("owner")
        assert listed["revoked"] and listed["pending"]
        if failure in {"PDB_LIST", "SESSION_LIST"}:
            assert results[-1].returncode in {17, 19}
            assert report.read_text() == previous
        elif failure == "kill":
            assert results[-1].returncode == 0
            assert observed(control) == (str(service.state.drive_generation()), {"wd1": ["0", "0", "1"]})
        else:
            assert results[-1].returncode == 0
            assert observed(control) == (str(service.state.drive_generation()), {"wd1": ["0", "0", "1"]})
            assert process.poll() is None
        errors.clear()
        files["sessions"].write_text("")
        result = await service.revoke_drive_device("owner", device["id"])
        assert result["pending"] is False
        [listed] = await service.drive_devices("owner")
        assert listed["revoked"] and not listed["pending"] and not listed["connected"]
    finally:
        if process:
            process.kill()
            process.wait(timeout=5)
