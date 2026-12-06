"""Viewer-relative Explorer labels do not change projected wiki content."""

import os

import pytest

from wiki_hub.drive import desktop_ini


def test_desktop_labels_are_independent_utf16_metadata():
    owned = desktop_ini("Team handbook")
    shared = desktop_ini("Team handbook (Alex)")
    assert owned != shared
    assert owned.decode("utf-16-le").startswith("\ufeff[.ShellClassInfo]")
    assert 'LocalizedResourceName="Team handbook (Alex)"' in shared.decode("utf-16-le")


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux filesystem features are required")
def test_labels_can_change_without_touching_page_content(tmp_path):
    wiki = tmp_path / "starter"
    wiki.mkdir()
    page = wiki / "index.md"
    page.write_bytes(b"# Stable bytes\n")
    ini = wiki / "desktop.ini"
    ini.write_bytes(desktop_ini("Starter (Alex)"))
    page_inode = page.stat().st_ino

    temporary = wiki / ".desktop-refresh"
    temporary.write_bytes(desktop_ini("Starter (Alexandra)"))
    os.replace(temporary, ini)

    assert ini.read_bytes() == desktop_ini("Starter (Alexandra)")
    assert page.read_bytes() == b"# Stable bytes\n"
    assert page.stat().st_ino == page_inode


def profile_name(data):
    """Win32 profile strings remove one matching pair of surrounding quotes."""
    line = next(line for line in data.decode("utf-16-le").splitlines() if line.startswith("LocalizedResourceName="))
    value = line.split("=", 1)[1].strip()
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return value[1:-1]
    return value


@pytest.mark.parametrize("label", ["Notes", '"Notes"', "'Notes'", '"@resource.dll,-1"'])
def test_profile_string_preserves_literal_title_quotes(label):
    assert profile_name(desktop_ini(label)) == label


@pytest.mark.parametrize(
    "label",
    ["@resource.dll,-1", r"@\\files.example.test\share\name.dll,-1", "  @resource.dll,-1  ", "\n" "@resource.dll,-1"],
)
def test_profile_string_never_requests_an_indirect_resource(label):
    value = profile_name(desktop_ini(label))
    assert value == "Wiki " + label.strip()
    assert not value.startswith("@")
