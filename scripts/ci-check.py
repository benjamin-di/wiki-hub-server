"""Run project checks with isolated test results and bounded command diagnostics."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

LOG_BYTES = 64 * 1024
PHASES = ("bootstrap", "lint", "tests", "diff")


class Cancelled(BaseException):
    def __init__(self, number):
        self.number = number


def stop(process):
    """Bound teardown, including children holding the output pipe after parent exit."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def command(argv, log, environment):
    """Stream output, retain its last 64 KiB and preserve the command's exit status."""
    process = None
    previous = {}
    pending = []
    tail = bytearray()
    status = 127

    def cancel(number, _frame):
        pending.append(number)
        if process is not None:
            raise Cancelled(pending[0])

    try:
        for number in (signal.SIGTERM, signal.SIGINT):
            previous[number] = signal.signal(number, cancel)
        if pending:
            raise Cancelled(pending[0])
        process = subprocess.Popen(
            argv, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True
        )
        if pending:
            raise Cancelled(pending[0])
        while chunk := os.read(process.stdout.fileno(), 4096):
            tail.extend(chunk)
            del tail[:-LOG_BYTES]
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        status = process.wait()
        status = 128 - status if status < 0 else status
    except Cancelled as interrupted:
        status = 128 + interrupted.number
    except OSError as error:
        # Avoid argument lists, environment dumps and exception strings in diagnostics.
        print(f"Command could not run ({type(error).__name__})", flush=True)
    finally:
        for number in previous:
            signal.signal(number, signal.SIG_IGN)
        if process is not None:
            stop(process)
            process.stdout.close()
        for number, handler in previous.items():
            signal.signal(number, handler)
        try:
            log.write_bytes(tail)
        except OSError:
            print("Command log could not be retained", flush=True)
    return status


def report_state(report):
    if report is None:
        return "not-applicable"
    try:
        root = ET.parse(report).getroot()
    except FileNotFoundError:
        return "missing"
    except (ET.ParseError, OSError):
        return "unreadable"
    return "present" if root.tag in ("testsuite", "testsuites") else "unreadable"


def run(phase):
    root = Path(".artifacts/wiki-ci").resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
        # A fresh directory for every invocation prevents stale or overwritten suites.
        destination = Path(tempfile.mkdtemp(prefix=f"{phase}-", dir=root))
    except OSError:
        # An unavailable artifact directory must not prevent the actual check.
        print("Artifacts unavailable; running with disposable reports", flush=True)
        with tempfile.TemporaryDirectory(prefix="wiki-ci-") as temporary:
            return run_phase(phase, Path(temporary))
    return run_phase(phase, destination)


def run_phase(phase, destination):
    environment = dict(os.environ, UV_PYTHON="3.12")
    report = destination / "junit.xml" if phase in ("tests", "browser") else None
    browser_command = (
        ["bash", "scripts/ci-check.sh", "browser-container", str(report)]
        if environment.get("FLEET_JENKINS", "").lower() == "true"
        and environment.get("WIKI_CI_BROWSER_INSIDE") != "1"
        else ["make", "check-browser", f"JUNIT_XML={report}"]
    )
    commands = {
        "bootstrap": [("git-lfs", ["git", "lfs", "version"]), ("dependencies", ["make", "bootstrap"])],
        "lint": [("lint", ["make", "check-lint"])],
        "tests": [("tests", ["make", "check-tests", f"JUNIT_XML={report}"])],
        "browser": [("browser", browser_command)],
        "diff": [("whitespace", ["make", "check-diff"])],
    }[phase]
    steps = []
    status = 0
    for name, argv in commands:
        started = time.monotonic()
        status = command(argv, destination / f"{name}.log", environment)
        seconds = round(time.monotonic() - started, 3)
        steps.append({"step": name, "exit_code": status, "seconds": seconds})
        print(f"{phase}/{name}: exit={status}, seconds={seconds}", flush=True)
        if status:
            break
    state = report_state(report)
    location = destination.relative_to(Path.cwd()) if destination.is_relative_to(Path.cwd()) else "temporary"
    print(f"{phase}: exit={status}, JUnit={state}, artifacts={location}", flush=True)
    try:
        (destination / "diagnostics.json").write_text(
            json.dumps({"phase": phase, "exit_code": status, "junit": state, "steps": steps}) + "\n"
        )
    except OSError:
        print("Command diagnostics could not be retained", flush=True)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=(*PHASES, "browser", "all"), nargs="?", default="all")
    phase = parser.parse_args().phase
    for selected in PHASES if phase == "all" else (phase,):
        status = run(selected)
        if status:
            return status
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
