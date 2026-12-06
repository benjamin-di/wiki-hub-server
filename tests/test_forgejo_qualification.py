"""Qualification subprocesses must never write inherited Git configuration."""

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "posix", reason="Native Forgejo qualification is Unix-only")
def test_native_qualification_confines_git_configuration(tmp_path, monkeypatch):
    script = Path(__file__).parents[1] / "scripts" / "qualify-forgejo.py"
    spec = importlib.util.spec_from_file_location("qualify_forgejo", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    external = tmp_path / "external.gitconfig"
    original = b"[sentinel]\n\tkeep = unchanged\n"
    external.write_bytes(original)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(external))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(external))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(tmp_path / "external-hooks"))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "external-repo"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "external-tree"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.hooksPath'='external'")
    monkeypatch.setenv("FORGEJO__git__HOME_PATH", str(tmp_path / "external-home"))
    monkeypatch.setenv("GITEA_WORK_DIR", str(tmp_path / "external-work"))
    root = tmp_path / "instance"
    root.mkdir()
    native = module.NativeForgejo(Path("/unused-forgejo"), root)
    try:
        assert {key for key in native.env if key.startswith("GIT_")} == {
            "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"}
        assert not any(key.startswith(("FORGEJO", "GITEA")) for key in native.env)
        assert native.env["GIT_CONFIG_NOSYSTEM"] == "1"
        for key in ("HOME", "XDG_CONFIG_HOME", "GNUPGHOME", "TMPDIR",
                    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            assert Path(native.env[key]).is_relative_to(root)
        # Forgejo initializes Git with this global write, using its own HOME.
        env = dict(native.env, HOME=str(root / "forgejo-child-home"))
        subprocess.run(["git", "config", "--global", "core.hooksPath", "synthetic-hooks"],
                       env=env, cwd=root, check=True, capture_output=True)
        result = subprocess.run(["git", "config", "--global", "--get", "core.hooksPath"],
                                env=env, cwd=root, check=True, capture_output=True, text=True)
        assert result.stdout.strip() == "synthetic-hooks"
        assert "synthetic-hooks" in (root / "git-home" / ".gitconfig").read_text()
        assert external.read_bytes() == original
    finally:
        native.close()
