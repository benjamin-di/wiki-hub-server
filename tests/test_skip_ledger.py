"""Verify the repo-owned skip-reason ledger and soak xfail hooks."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

CONFTEST = Path(__file__).with_name("conftest.py")
CI_HELPER = Path(__file__).with_name("_ci_browser_diagnostics.py")

try:
    from _ci_browser_diagnostics import CI_CLEAN_ENV_KEYS, CI_ENV_CASES
except ImportError:
    CI_CLEAN_ENV_KEYS = ()
    CI_ENV_CASES = []


def _clean_env(**updates: str) -> dict[str, str]:
    excluded = {"ENFORCE_SKIP_LEDGER", "SOAK_XFAIL", "WIKI_TEST_BROWSER", "PYTEST_ADDOPTS", *CI_CLEAN_ENV_KEYS}
    env = {k: v for k, v in os.environ.items() if k not in excluded}
    env.update(updates)
    return env


def _run_suite(tmp_path: Path, body: str, **env_updates: str) -> subprocess.CompletedProcess[str]:
    suite = tmp_path / "suite"
    suite.mkdir(exist_ok=True)
    shutil.copy2(CONFTEST, suite / "conftest.py")
    if CI_HELPER.is_file():
        shutil.copy2(CI_HELPER, suite / CI_HELPER.name)
    (suite / "test_case.py").write_text(body, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", str(suite)],
        cwd=tmp_path,
        env=_clean_env(**env_updates),
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("env_key,env_val", [("ENFORCE_SKIP_LEDGER", "1"), *CI_ENV_CASES])
def test_unlisted_skip_fails_when_enforced(tmp_path: Path, env_key: str, env_val: str) -> None:
    proc = _run_suite(
        tmp_path,
        "import pytest\n\n"
        "@pytest.mark.skip(reason='unlisted temporary skip')\n"
        "def test_skipped_case():\n"
        "    assert True\n",
        **{env_key: env_val},
    )
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "UNLISTED SKIP" in proc.stdout
    assert "unlisted temporary skip" in proc.stdout


def test_browser_skip_allowed_without_browser_env_and_rejected_with_it(tmp_path: Path) -> None:
    body = (
        "import pytest\n\n"
        "@pytest.mark.skip(reason='Run make check-browser to enable Chromium')\n"
        "def test_browser_skip():\n"
        "    assert True\n"
    )
    without_browser = _run_suite(tmp_path, body, ENFORCE_SKIP_LEDGER="1")
    assert without_browser.returncode == 0, without_browser.stdout + without_browser.stderr

    with_browser = _run_suite(tmp_path, body, ENFORCE_SKIP_LEDGER="1", WIKI_TEST_BROWSER="chromium")
    assert with_browser.returncode != 0, with_browser.stdout + with_browser.stderr
    assert "UNLISTED SKIP" in with_browser.stdout


@pytest.mark.parametrize("env_key,env_val", [("SOAK_XFAIL", "1"), *CI_ENV_CASES])
def test_soak_marker_xfails_in_ci_and_fails_locally(tmp_path: Path, env_key: str, env_val: str) -> None:
    body = (
        "import pytest\n\n"
        "@pytest.mark.soak\n"
        "def test_flaky_soak():\n"
        "    assert False\n"
    )
    in_ci = _run_suite(tmp_path, body, **{env_key: env_val})
    assert in_ci.returncode == 0, in_ci.stdout + in_ci.stderr
    assert "1 xfailed" in in_ci.stdout

    local = _run_suite(tmp_path, body)
    assert local.returncode != 0, local.stdout + local.stderr
    assert "1 failed" in local.stdout
