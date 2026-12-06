"""Browser setup/downloads and actual PowerShell bootstrap, without native side effects."""

import base64
import shutil
import subprocess
from dataclasses import replace

import pytest
from starlette.testclient import TestClient
from test_http_mcp import FixtureVerifier

from wiki_hub.drive_setup import windows_launcher, windows_script
from wiki_hub.server import create_app


def drive_app(settings, service):
    # These public downloads only need the configured drive; no file-server operations.
    settings = replace(settings, drive_dir=settings.state_dir / "drive",
                       drive_control_dir=settings.state_dir / "control", drive_server="files.example.test")
    return create_app(settings, service, FixtureVerifier())


def test_browser_gets_setup_while_existing_powershell_gets_script(settings, service):
    app = drive_app(settings, service)
    with TestClient(app) as client:
        page = client.get("/drive/windows", headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
        assert "Your wikis." in page.text and "Download for Windows" in page.text
        assert 'download="Wiki-Connect.cmd"' in page.text
        assert "__WIKI" not in page.text and "Invoke-WikiDriveApi" not in page.text
        assert page.headers["vary"] == "Accept" and page.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        for headers in ({}, {"Accept": "*/*"}, {"Accept": "text/plain"}):
            script = client.get("/drive/windows", headers=headers)
            assert script.headers["content-type"].startswith("text/plain")
            assert script.text == windows_script(settings.public_url, "connect")
            assert script.headers["vary"] == "Accept"
        explicit = client.get("/drive/windows?format=script", headers={"Accept": "text/html"})
        assert explicit.text == script.text
        assert not service.state.drive_devices("owner")


@pytest.mark.parametrize("action", ["connect", "disconnect"])
def test_public_launcher_is_attachment_pinned_to_configured_origin(settings, service, action):
    with TestClient(drive_app(settings, service)) as client:
        response = client.get(f"/drive/windows?format=launcher&action={action}",
                              headers={"Host": "untrusted.example.test"})
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-disposition"] == f'attachment; filename="Wiki-{action.title()}.cmd"'
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "no-store"
        assert b"\r\n" in response.content and "-NoExit" in response.text
        command = decode_launcher(response.text)
        assert settings.public_url + "/drive/windows?format=script&action=" + action in command
        assert "untrusted.example.test" not in command and "-ExecutionPolicy" not in response.text
        assert "-MaximumRedirection 0" in command and "-TimeoutSec 30" in command
        assert max(map(len, response.text.splitlines())) < 8191
        page = client.get(f"/drive/windows?format=page&action={action}")
        assert "Approve in your browser" in page.text
        assert f"action={action}" in page.text and "run it as administrator" in page.text


def test_setup_downloads_refuse_disabled_drive_or_invalid_parameters(settings, service):
    with TestClient(create_app(settings, service, FixtureVerifier())) as client:
        for format_ in ("page", "launcher", "script"):
            assert client.get("/drive/windows?format=" + format_).status_code == 404
    with TestClient(drive_app(settings, service)) as client:
        assert client.get("/drive/windows?format=launcher&action=erase").status_code == 400
        assert client.get("/drive/windows?format=executable").status_code == 400


def test_download_refuses_insecure_or_unrepresentably_long_server():
    with pytest.raises(ValueError, match="HTTPS"):
        windows_launcher("http://wiki.example.test", "connect", "example")
    with pytest.raises(ValueError, match="too long"):
        windows_launcher("https://wiki.example.test/" + "x" * 3000, "connect", "example")


def decode_launcher(value):
    encoded = value.split("-EncodedCommand ", 1)[1].strip()
    return base64.b64decode(encoded, validate=True).decode("utf-16-le")


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
@pytest.mark.parametrize("outcome", ["matching", "changed", "html", "offline", "redirect"])
def test_download_bootstrap_executes_only_exact_script_without_redirects(tmp_path, outcome):
    # Execute the actual launcher payload in PowerShell. Replace only the network request,
    # so integrity failure/HTML/download errors cannot execute the downloaded text.
    script = "Write-Output 'SYNTHETIC-HELPER-EXECUTED'\n"
    received = script if outcome == "matching" else script + "Write-Output 'CHANGED-HELPER'\n"
    content_type = "text/html" if outcome == "html" else "text/plain; charset=utf-8"
    command = decode_launcher(windows_launcher("https://wiki.example.test", "connect", script))
    stub = """function Invoke-WebRequest {
    param($Uri, [switch]$UseBasicParsing, $MaximumRedirection, $TimeoutSec)
    if ($Uri -ne 'https://wiki.example.test/drive/windows?format=script&action=connect' -or
        $MaximumRedirection -ne 0 -or $TimeoutSec -ne 30) { throw 'Unsafe download request' }
"""
    if outcome in ("offline", "redirect"):
        stub += "    throw 'Synthetic download refused'\n"
    else:
        stub += ("    return @{Content = '" + received.replace("'", "''")
                 + "'; Headers = @{'Content-Type' = '" + content_type + "'}}\n")
    path = tmp_path / "bootstrap.ps1"
    path.write_text(stub + "}\n" + command)
    result = subprocess.run([shutil.which("pwsh"), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(path)],
                            text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ("SYNTHETIC-HELPER-EXECUTED" in result.stdout) == (outcome == "matching"), result.stdout
    if outcome != "matching":
        assert "Wiki setup could not finish:" in result.stdout
        assert "CHANGED-HELPER" not in result.stdout


def test_launcher_treats_shell_metacharacters_in_configured_address_as_data():
    server = "https://wiki.example.test/path'quote&x=%PATH%"
    value = windows_launcher(server, "connect", "example")
    assert server not in value
    assert "path''quote&x=%PATH%/drive/windows" in decode_launcher(value)
