"""The one-line Windows drive connection, run in real PowerShell against the in-process application."""
import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
from dataclasses import replace
from importlib.resources import files

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient
from test_drive import FakeAgent, drive_service, drive_settings  # noqa: F401 - shared fixtures
from test_http_mcp import FixtureVerifier

from wiki_hub.server import create_app
from wiki_hub.service import Service

pytestmark = pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux ACL support is required")


def run_helper_probe(tmp_path, probe, script=None):
    if script is None:
        script = files("wiki_hub").joinpath("drive_windows.ps1").read_text()
    script = script.rsplit("Invoke-WikiDrive '__WIKI_ACTION__'", 1)[0]
    harness = tmp_path / "probe.ps1"
    prefix = "\n$env:WIKI_CONFIG_DIR = '" + str(tmp_path).replace("'", "''") + "'\n"
    harness.write_text(script + prefix + "$ErrorActionPreference = 'Stop'\n" + probe)
    return subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(harness)],
                          capture_output=True, text=True, timeout=30)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_same_session_upgrade_does_not_reuse_unchecked_credential_delete(tmp_path):
    script = files("wiki_hub").joinpath("drive_windows.ps1").read_text()
    # Only substitute the new native boundary; initialization and type selection stay real.
    script, replaced = re.subn(
        r'\[DllImport\("advapi32.dll", EntryPoint = "CredDeleteW"[^\n]*\)\]\n'
        r'    static extern bool CredDelete\(string target, int type, int flags\);',
        'static bool CredDelete(string target, int type, int flags) { '
        'Marshal.SetLastPInvokeError(5); return false; }', script)
    assert replaced == 1
    result = run_helper_probe(tmp_path, r'''
# A previous helper ran in this same process and retained its unchecked native wrapper.
Add-Type -TypeDefinition @'
public static class WikiHubDriveCredential {
    public static int DeleteCalls = 0;
    public static void Delete(string target) { DeleteCalls++; }
}
'@
$failure = $null
try { Remove-WikiDriveCredential 'files.example.test' } catch { $failure = $_ }
if (-not $failure -or $failure.Exception.InnerException.NativeErrorCode -ne 5) {
    throw 'The updated helper reused unchecked credential deletion.'
}
if ([WikiHubDriveCredential]::DeleteCalls -ne 0) { throw 'The obsolete wrapper was used.' }
''', script=script)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
@pytest.mark.parametrize("native_error", [0, 5, 1168])
def test_native_credential_delete_reports_failure_except_already_absent(tmp_path, native_error):
    script = files("wiki_hub").joinpath("drive_windows.ps1").read_text()
    source = re.search(r"Add-Type -TypeDefinition @'\n(.*?)\n'@", script, re.S)[1]
    # Execute the actual C# wrapper with only the native CredDeleteW boundary replaced.
    source, replaced = re.subn(
        r'\[DllImport\("advapi32.dll", EntryPoint = "CredDeleteW"[^\n]*\)\]\n'
        r'    static extern bool CredDelete\(string target, int type, int flags\);',
        'static bool CredDelete(string target, int type, int flags) { '
        f'Marshal.SetLastPInvokeError({native_error}); return {str(native_error == 0).lower()}; }}', source)
    assert replaced == 1
    probe = "Add-Type -TypeDefinition @'\n" + source + "\n'@\n" + r'''
$failure = $null
try { Remove-WikiDriveCredential 'files.example.test' } catch { $failure = $_ }
'''
    if native_error == 5:
        probe += r'''
if (-not $failure -or $failure.Exception.InnerException.NativeErrorCode -ne 5) {
    throw 'Credential deletion failure was hidden or replaced.'
}
'''
    else:
        probe += "if ($failure) { throw $failure }\n"
    result = run_helper_probe(tmp_path, probe)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_mapping_query_failure_is_not_an_empty_mapping_list(tmp_path):
    result = run_helper_probe(tmp_path, r'''
function Invoke-WikiDriveNet($Arguments) { return @{ ExitCode = 5; Output = 'private tool output' } }
try { Get-WikiDriveMappings; throw 'Query failure was ignored.' }
catch {
    if ($_.Exception.Message -ne 'Windows could not list network mappings (net use exit 5).') { throw }
}
''')
    assert result.returncode == 0, result.stderr
    assert "private tool output" not in result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_unmap_failure_attempts_every_matching_share_and_keeps_unrelated_mapping(tmp_path):
    result = run_helper_probe(tmp_path, r'''
$global:Calls = @()
function Get-WikiDriveMappings {
    return @{ 'W:' = '\\files.example.test\wikis'; 'I:' = '\\files.example.test\inbox';
              'L:' = '\\other.example.test\documents' }
}
function Invoke-WikiDriveNet($Arguments) {
    $global:Calls += $Arguments[1]
    return @{ ExitCode = 5; Output = 'private tool output' }
}
$failure = $null
try { Dismount-WikiDriveShares @('\\files.example.test\wikis', '\\files.example.test\inbox') }
catch { $failure = $_ }
if ($global:Calls.Count -ne 2 -or 'W:' -notin $global:Calls -or 'I:' -notin $global:Calls) {
    throw 'Matching shares were skipped or unrelated mappings were changed.'
}
if (-not $failure -or $failure.Exception.Message -notlike 'Windows could not remove * (net use exit 5).') {
    throw 'Native unmap failure was hidden.'
}
''')
    assert result.returncode == 0, result.stderr
    assert "private tool output" not in result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
@pytest.mark.parametrize("failed_step", ["unmap", "credential", "revoke"])
def test_disconnect_attempts_independent_cleanup_and_preserves_first_error(tmp_path, failed_step):
    result = run_helper_probe(tmp_path, "$global:FailedStep = '" + failed_step + "'\n" + r'''
$global:Calls = @()
function Dismount-WikiDriveShares($Shares) {
    $global:Calls += 'unmap'
    if ($global:FailedStep -eq 'unmap') { throw 'original-unmap-failure' }
}
function Remove-WikiDriveCredential($Server) {
    $global:Calls += 'credential'
    if ($global:FailedStep -in @('unmap', 'credential')) { throw 'original-credential-failure' }
}
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    $global:Calls += $Path
    if ($Path -like '*/first/revoke') { throw 'original-revoke-failure' }
    return @{ revoked = $true; pending = $false }
}
$status = @{ server = 'files.example.test'; unc = '\\files.example.test\wikis'; devices = @(
    @{ id = 'first'; name = 'LAPTOP'; revoked = $false; pending = $false },
    @{ id = 'second'; name = 'LAPTOP'; revoked = $true; pending = $true },
    @{ id = 'other'; name = 'DESKTOP'; revoked = $false; pending = $false }
) }
$failure = $null
Set-WikiDriveRecord @{ device = 'first'; unc = $status.unc; target = $status.server;
    pending_revocations = @('second'); cleanup_only = $false }
try { Disconnect-WikiDrive 'synthetic' $status 'LAPTOP' } catch { $failure = $_ }
$expected = @('unmap', 'credential', '/api/drive/devices/first/revoke', '/api/drive/devices/second/revoke')
if (($global:Calls -join '|') -ne ($expected -join '|')) { throw 'Independent cleanup was skipped.' }
if (-not $failure -or $failure.Exception.Message -ne "original-$($global:FailedStep)-failure") {
    throw 'The original cleanup error was replaced or hidden.'
}
''')
    assert result.returncode == 0, result.stderr
    assert "Disconnected the Wiki drive" not in result.stdout


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
@pytest.mark.parametrize("response", ["@{}", "@{ revoked = $false; pending = $false }", "@{ revoked = $true }"])
def test_disconnect_requires_explicit_server_confirmation(tmp_path, response):
    result = run_helper_probe(tmp_path, r'''
function Dismount-WikiDriveShares($Shares) { }
function Remove-WikiDriveCredential($Server) { }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) { return ''' + response + r''' }
$status = @{ server = 'files.example.test'; unc = '\\files.example.test\wikis'; devices = @(
    @{ id = 'first'; name = 'LAPTOP'; revoked = $false; pending = $false }
) }
Set-WikiDriveRecord @{ device = 'first'; unc = $status.unc; target = $status.server;
    pending_revocations = @(); cleanup_only = $false }
try { Disconnect-WikiDrive 'synthetic' $status 'LAPTOP' }
catch { Write-Host 'Revocation not confirmed.' }
''')
    assert result.returncode == 0, result.stderr
    assert "1 login(s) revoked" not in result.stdout
    assert "not confirmed" in result.stdout or "server revocation is pending" in result.stdout

# Windows operations are replaced after the served script is loaded; everything else runs as served.
HARNESS = r"""
param([string]$Server, [string]$Action, [string]$StatePath)
$env:WIKI_CONFIG_DIR = Split-Path $StatePath
$text = Invoke-RestMethod -Uri "$Server/drive/windows?action=$Action" -UseBasicParsing
$text = $text -replace "(?m)^Invoke-WikiDrive '[a-z]+'\s*$", ''
. ([scriptblock]::Create($text))
$saved = Get-Content -Raw $StatePath | ConvertFrom-Json
$global:State = @{ mapped = @{}; credentials = @{}; labels = @{}; calls = @() }
foreach ($name in 'mapped', 'credentials', 'labels') {
    foreach ($p in $saved.$name.PSObject.Properties) { $global:State[$name][$p.Name] = $p.Value }
}
function Assert-WikiDriveWindows { }
function Open-WikiDriveBrowser([string]$Address) { $global:State.opened = $Address }
function Open-WikiDriveFolder([string]$Letter) { }
function Test-WikiDriveLetterInUse([string]$Letter) { return $false }
function Save-WikiDriveCredential([string]$Target, [string]$User, [string]$Password) {
    $global:State.credentials[$Target] = @($User, $Password)
}
function Remove-WikiDriveCredential([string]$Target) { $global:State.credentials.Remove($Target) }
function Set-WikiDriveLabel([string]$Unc, [string]$Text) { $global:State.labels[$Unc] = $Text }
function Invoke-WikiDriveNet([string[]]$Arguments) {
    $global:State.calls += ,($Arguments -join ' ')
    if ($Arguments.Count -eq 1) {
        $lines = foreach ($l in $global:State.mapped.Keys) {
            "OK           $l        $($global:State.mapped[$l])   Microsoft Windows Network"
        }
        return @{ Output = ($lines -join "`n"); ExitCode = 0 }
    }
    if ($Arguments[1] -eq '/?') { return @{ Output = 'NET USE [/REQUIREINTEGRITY] [/REQUIREPRIVACY]'; ExitCode = 0 } }
    if ($Arguments -contains '/delete') {
        $global:State.mapped.Remove($Arguments[1])
        return @{ Output = ''; ExitCode = 0 }
    }
    if ($env:WIKI_FAIL_MAP) { return @{ Output = 'System error 53 has occurred.'; ExitCode = 2 } }
    $global:State.mapped[$Arguments[1]] = $Arguments[2]
    return @{ Output = ''; ExitCode = 0 }
}
$env:COMPUTERNAME = 'LAPTOP'
if ($env:WIKI_TEST_COMPUTER) { $env:COMPUTERNAME = $env:WIKI_TEST_COMPUTER }
Invoke-WikiDrive $Action
$global:State | ConvertTo-Json -Depth 5 | Set-Content -Path $StatePath
"""


def fake_identity(base, polls):
    async def discovery(_request):
        return JSONResponse({"device_authorization_endpoint": base + "/oidc/device",
                             "token_endpoint": base + "/oidc/token"})

    async def device(request: Request):
        form = await request.form()
        assert form["client_id"] == "wiki-cli" and form["resource"] == "https://wiki.example.test/mcp"
        return JSONResponse({"device_code": "synthetic-device", "user_code": "ABCD-EFGH",
                             "verification_uri": base + "/oidc/device-login",
                             "verification_uri_complete": base + "/oidc/device-login?code=ABCD-EFGH",
                             "interval": 1, "expires_in": 60})

    async def token(request: Request):
        form = await request.form()
        assert form["device_code"] == "synthetic-device"
        polls.append(form["grant_type"])
        if len(polls) % 2:
            return JSONResponse({"error": "authorization_pending"}, status_code=400)
        return JSONResponse({"access_token": "owner-token", "token_type": "Bearer", "expires_in": 300})

    return Starlette(routes=[Route("/.well-known/openid-configuration", discovery),
                             Route("/device", device, methods=["POST"]), Route("/token", token, methods=["POST"])])


def test_the_script_is_served_without_sign_in_only_when_the_drive_exists(drive_service, drive_settings,  # noqa: F811
                                                                         settings):
    with TestClient(create_app(drive_settings, drive_service, FixtureVerifier())) as client:
        served = client.get("/drive/windows")
        assert served.status_code == 200 and served.headers["content-type"].startswith("text/plain")
        assert "$WikiDriveServer = 'https://wiki.example.test'" in served.text
        assert served.text.rstrip().endswith("Invoke-WikiDrive 'connect'") and "__WIKI" not in served.text
        assert client.get("/drive/windows?action=disconnect").text.rstrip().endswith("Invoke-WikiDrive 'disconnect'")
        assert client.get("/drive/windows?action=format").status_code == 400
    # A disabled installation needs separate state: disabling an existing Drive
    # must now refuse readiness rather than forget its original served storage.
    disabled_settings = replace(settings, state_dir=settings.state_dir / "disabled",
                                workspace_dir=settings.workspace_dir / "disabled")
    disabled = Service(disabled_settings, drive_service.forgejo)
    with TestClient(create_app(disabled_settings, disabled, FixtureVerifier())) as client:
        assert client.get("/drive/windows").status_code == 404


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_disconnect_retries_pending_revocations_and_reports_server_confirmation(tmp_path):
    script = files("wiki_hub").joinpath("drive_windows.ps1").read_text()
    script = script.rsplit("Invoke-WikiDrive '__WIKI_ACTION__'", 1)[0]
    harness = tmp_path / "pending.ps1"
    harness.write_text(script + "\n$env:WIKI_CONFIG_DIR = '" + str(tmp_path).replace("'", "''") + "'\n" + r'''
$ErrorActionPreference = 'Stop'
$global:Calls = @()
$global:Pending = $true
function Dismount-WikiDriveShares($Shares) { }
function Remove-WikiDriveCredential($Server) { }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    $global:Calls += $Path
    return @{ revoked = $true; pending = $global:Pending }
}
$status = @{ server = 'files.example.test'; unc = '\\files.example.test\wikis'; devices = @(
    @{ id = 'drive-test'; name = 'LAPTOP'; revoked = $false; pending = $false },
    @{ id = 'drive-other'; name = 'DESKTOP'; revoked = $false; pending = $false }
) }
Set-WikiDriveRecord @{ device = 'drive-test'; unc = $status.unc; target = $status.server;
    pending_revocations = @(); cleanup_only = $false }
Disconnect-WikiDrive 'synthetic' $status 'LAPTOP'
$status.devices[0].revoked = $true
$status.devices[0].pending = $true
$global:Pending = $false
Disconnect-WikiDrive 'synthetic' $status 'LAPTOP'
$unexpected = @($global:Calls | Where-Object { $_ -ne '/api/drive/devices/drive-test/revoke' })
if ($global:Calls.Count -ne 2 -or $unexpected.Count) {
    throw 'Revocation was not retried for this computer alone.'
}
''')
    result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(harness)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "server revocation is pending" in result.stdout
    assert result.stdout.count("1 login(s) revoked") == 1


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
async def test_one_line_windows_connection_repairs_and_disconnects(drive_service, drive_settings, tmp_path):  # noqa: F811
    await drive_service.create("owner", "starter", "Starter")
    agent = FakeAgent(drive_settings.drive_control_dir)
    agent_task = asyncio.create_task(agent.run())
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    polls = []
    hub = create_app(replace(drive_settings, public_url=base, oidc_issuer=base + "/oidc"), drive_service,
                     FixtureVerifier())
    app = Starlette(routes=[Mount("/oidc", fake_identity(base, polls)), Mount("/", hub)])
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    harness = tmp_path / "harness.ps1"
    harness.write_text(HARNESS)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"mapped": {"L:": "\\\\192.0.2.10\\shared"}, "credentials": {}, "labels": {}}))

    async def run(action, **env):
        process = await asyncio.create_subprocess_exec(
            "pwsh", "-NoProfile", "-NonInteractive", "-File", str(harness), base, action, str(state_path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env={**os.environ, **env})
        output = (await asyncio.wait_for(process.communicate(), 120))[0].decode()
        assert process.returncode == 0, output
        return output, json.loads(state_path.read_text())

    other = None

    def devices():
        return {d["id"]: d for d in drive_service.state.drive_devices("owner") if d["id"] != other}

    try:
        while not server.started:
            await asyncio.sleep(0.05)
        output, state = await run("connect")
        assert "Connected. Your wikis are in Explorer as W: (Wiki)." in output, output
        assert "edit pages in the wiki folder of 1 wiki(s)" in output and polls
        assert state["opened"].endswith("?code=ABCD-EFGH")
        assert state["mapped"] == {"L:": "\\\\192.0.2.10\\shared", "W:": "\\\\files.example.test\\wikis",
                                   "I:": "\\\\files.example.test\\inbox"}
        assert state["labels"] == {"\\\\files.example.test\\wikis": "Wiki",
                                   "\\\\files.example.test\\inbox": "Wiki Inbox"}
        login, password = state["credentials"]["files.example.test"]
        assert login == "wd1" and len(password) >= 40 and password not in output
        mapped = "use W: \\\\files.example.test\\wikis /persistent:yes /requireprivacy /requireintegrity"
        assert mapped in state["calls"]
        first = [d for d in devices().values() if not d["revoked"]]
        assert [d["name"] for d in first] == ["LAPTOP"]

        # A fresh process after a rename replaces only its recorded device, despite duplicate display names.
        duplicate = await drive_service.add_drive_device("owner", "LAPTOP")
        other = duplicate["device"]["id"]
        output, state = await run("connect", WIKI_TEST_COMPUTER="RENAMED")
        assert state["credentials"]["files.example.test"][0] == "wd3" and state["mapped"]["W:"].endswith("wikis")
        assert devices()[first[0]["id"]]["revoked"] == 1
        assert [d["name"] for d in devices().values() if not d["revoked"]] == ["RENAMED"]
        assert not drive_service.state.drive_device(other)["revoked"]

        # A mapping that fails leaves no usable login behind and says so.
        output, state = await run("connect", WIKI_FAIL_MAP="1")
        assert "The Wiki drive was not connected: Windows could not map W:" in output, output
        assert state["credentials"] == {} and "W:" not in state["mapped"]
        assert all(d["revoked"] for d in devices().values())

        await run("connect")
        output, state = await run("disconnect")
        assert "Disconnected the Wiki drive from this computer (1 login(s) revoked)." in output, output
        assert state["credentials"] == {} and state["mapped"] == {"L:": "\\\\192.0.2.10\\shared"}
        assert all(d["revoked"] for d in devices().values())
        assert not drive_service.state.drive_device(other)["revoked"]
    finally:
        server.should_exit = True
        await serving
        agent.running = False
        await agent_task


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
@pytest.mark.parametrize("action", ["connect", "disconnect"])
@pytest.mark.parametrize("old_name", ["BEFORE-RENAME", "LAPTOP"])
def test_device_identity_uses_recorded_id_not_computer_name(tmp_path, action, old_name):
    probe = r"""
$global:Record = @{ schema = 1; server = $WikiDriveServer; device = 'mine';
    unc = '\\files.example.test\wikis'; target = 'files.example.test'; pending_revocations = @() }
$global:Revoked = @()
function Get-WikiDriveRecord { return $global:Record }
function Set-WikiDriveRecord($Record) { $global:Record = $Record }
function Get-WikiDriveMappings { return @{} }
function Test-WikiDriveLetterInUse($Letter) { return $false }
function Save-WikiDriveCredential($Target, $User, $Password) { }
function Remove-WikiDriveCredential($Target) { }
function Dismount-WikiDriveShares($Uncs) { }
function Mount-WikiDriveShare($Letter, $Unc) { }
function Set-WikiDriveLabel($Unc, $Text) { }
function Open-WikiDriveFolder($Letter) { }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    if ($Path -eq '/api/drive/devices') {
        return @{ device = @{ id = 'new' }; server = 'files.example.test';
            unc = '\\files.example.test\wikis'; login = 'synthetic'; password = 'synthetic-password' }
    }
    $global:Revoked += $Path
    return @{ revoked = $true; pending = $false }
}
$status = @{ server = 'files.example.test'; unc = '\\files.example.test\wikis'; wikis = @(); devices = @(
    @{ id = 'mine'; name = 'OLD_NAME'; revoked = $false; pending = $false },
    @{ id = 'other'; name = 'LAPTOP'; revoked = $false; pending = $false }) }
ACTION-WikiDrive 'synthetic' $status 'LAPTOP'
if (($global:Revoked -join '|') -ne '/api/drive/devices/mine/revoke') {
    throw 'The helper selected device names instead of the recorded device ID.'
}
""".replace("OLD_NAME", old_name).replace("ACTION", action.capitalize())
    result = run_helper_probe(tmp_path, probe)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_record_is_server_scoped_non_secret_atomic_and_corruption_is_not_absence(tmp_path):
    result = run_helper_probe(tmp_path, r"""
$record = @{ device = 'mine'; unc = '\\files.example.test\wikis'; target = 'files.example.test';
    pending_revocations = @('pending'); cleanup_only = $true; password = 'never-store'; token = 'never-store' }
Set-WikiDriveRecord $record
$path = Get-WikiDriveRecordPath
$first = [IO.File]::ReadAllText($path)
if ($first -match 'never-store|password|token') { throw 'Secrets entered device metadata.' }
$record.pending_revocations = @()
Set-WikiDriveRecord $record
$loaded = Get-WikiDriveRecord
if ($loaded.device -ne 'mine' -or @($loaded.pending_revocations).Count) { throw 'Record did not roundtrip.' }
$WikiDriveServer = 'https://other.example.test'
if ((Get-WikiDriveRecordPath) -eq $path -or (Get-WikiDriveRecord)) { throw 'Server records overlap.' }
$WikiDriveServer = '__WIKI_SERVER__'
[IO.File]::WriteAllText($path, '{broken')
$failure = $null
try { Get-WikiDriveRecord } catch { $failure = $_ }
if (-not $failure -or [IO.File]::ReadAllText($path) -ne '{broken') { throw 'Corrupt record was discarded.' }
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
@pytest.mark.parametrize("action", ["connect", "disconnect"])
def test_missing_record_never_guesses_legacy_device_from_matching_name(tmp_path, action):
    result = run_helper_probe(tmp_path, r"""
function Get-WikiDriveMappings { return @{ 'W:' = '\\files.example.test\wikis' } }
function Invoke-WikiDriveApi { throw 'A server credential was changed.' }
function Remove-WikiDriveCredential { throw 'A saved login was changed.' }
function Dismount-WikiDriveShares { throw 'A mapping was changed.' }
$status = @{ server = 'files.example.test'; unc = '\\files.example.test\wikis'; devices = @(
    @{ id = 'unknown'; name = 'LAPTOP'; revoked = $false }) }
$failure = $null
try { ACTION-WikiDrive 'synthetic' $status 'LAPTOP' } catch { $failure = $_ }
if (-not $failure -or $failure.Exception.Message -notlike '*no local device record*') {
    throw 'The legacy connection was guessed or changed.'
}
""".replace("ACTION", action.capitalize()))
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_pending_record_blocks_new_device_until_confirmation(tmp_path):
    result = run_helper_probe(tmp_path, r"""
Set-WikiDriveRecord @{ device = 'mine'; unc = '\\files.example.test\wikis'; target = 'files.example.test';
    pending_revocations = @('older'); cleanup_only = $false }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    if ($Path -ne '/api/drive/devices/older/revoke') { throw 'A replacement was issued or wrong ID revoked.' }
    return @{ revoked = $true; pending = $true }
}
$status = @{ devices = @(@{ id = 'mine' }, @{ id = 'older' }) }
$failure = $null
try { Connect-WikiDrive 'synthetic' $status 'RENAMED' } catch { $failure = $_ }
$record = Get-WikiDriveRecord
if (-not $failure -or $failure.Exception.Message -notlike 'Device revocation is pending*' -or
    $record.device -ne 'mine' -or ($record.pending_revocations -join '|') -ne 'older') {
    throw 'Pending identity was forgotten or replaced.'
}
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_record_from_another_signed_in_account_does_not_change_local_or_remote_state(tmp_path):
    result = run_helper_probe(tmp_path, r"""
Set-WikiDriveRecord @{ device = 'mine'; unc = '\\files.example.test\wikis'; target = 'files.example.test';
    pending_revocations = @(); cleanup_only = $false }
function Invoke-WikiDriveApi { throw 'A server credential was changed.' }
function Dismount-WikiDriveShares { throw 'A mapping was changed.' }
$status = @{ devices = @(@{ id = 'other'; name = 'LAPTOP' }) }
foreach ($action in 'connect', 'disconnect') {
    $failure = $null
    try { & ($action + '-WikiDrive') 'synthetic' $status 'LAPTOP' } catch { $failure = $_ }
    if (-not $failure -or $failure.Exception.Message -notlike 'Sign in as the account*') {
        throw 'Wrong account accepted.'
    }
}
if ((Get-WikiDriveRecord).device -ne 'mine') { throw 'The old identity was discarded.' }
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_externally_revoked_record_stays_pending_before_replacement(tmp_path):
    result = run_helper_probe(tmp_path, r"""
Set-WikiDriveRecord @{ device = 'mine'; unc = '\\files.example.test\wikis'; target = 'files.example.test';
    pending_revocations = @(); cleanup_only = $false }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    if ($Path -ne '/api/drive/devices/mine/revoke') { throw 'Replacement issued while revocation pending.' }
    return @{ revoked = $true; pending = $true }
}
$status = @{ devices = @(@{ id = 'mine'; revoked = $true; pending = $true }) }
$failure = $null
try { Connect-WikiDrive 'synthetic' $status 'RENAMED' } catch { $failure = $_ }
if (-not $failure -or $failure.Exception.Message -notlike 'Device revocation is pending*' -or
    ((Get-WikiDriveRecord).pending_revocations -join '|') -ne 'mine') { throw 'Revocation was skipped.' }
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_setup_lock_prevents_concurrent_authentication_and_replacement(tmp_path):
    result = run_helper_probe(tmp_path, r"""
function Assert-WikiDriveWindows { }
function Get-WikiDriveToken { throw 'Authentication unexpectedly started.' }
$path = Get-WikiDriveRecordPath
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path)) | Out-Null
$held = [IO.File]::Open($path + '.lock', 'OpenOrCreate', 'ReadWrite', 'None')
try { Invoke-WikiDrive 'connect' } finally { $held.Dispose() }
""")
    assert result.returncode == 0, result.stderr
    assert "Another Wiki Drive setup" in result.stdout
    assert "Authentication unexpectedly started" not in result.stdout


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
@pytest.mark.parametrize("failed_step", ["save", "map", "record", "revoke", "pending"])
def test_replacement_journals_identity_and_preserves_retry_or_previous_login(tmp_path, failed_step):
    result = run_helper_probe(tmp_path, "$global:FailedStep = '" + failed_step + "'\n" + r"""
Set-WikiDriveRecord @{ device = 'old'; unc = '\\files.example.test\wikis'; target = 'files.example.test';
    pending_revocations = @(); cleanup_only = $false }
$global:OriginalWrite = ${function:Set-WikiDriveRecord}
$global:Writes = 0
function Set-WikiDriveRecord($Record) {
    $global:Writes++
    if ($global:FailedStep -eq 'record' -and $global:Writes -eq 2) { throw 'original-record' }
    & $global:OriginalWrite $Record
}
$global:Calls = @()
$global:Credential = @{ device = @{ id = 'new' }; unc = '\\files.example.test\wikis';
    server = 'files.example.test'; login = 'synthetic'; password = 'synthetic-password' }
function Get-WikiDriveMappings { return @{ 'W:' = '\\files.example.test\wikis' } }
function Save-WikiDriveCredential($Target, $User, $Password) {
    if ((Get-WikiDriveRecord).device -ne 'new') { throw 'Credential changed before journal.' }
    $global:Calls += 'save'
    if ($global:FailedStep -eq 'save') { throw 'original-save' }
}
function Dismount-WikiDriveShares($Shares) { $global:Calls += 'unmap' }
function Remove-WikiDriveCredential($Target) { $global:Calls += 'delete' }
function Mount-WikiDriveShare($Letter, $Unc) {
    if ($global:FailedStep -eq 'map') { throw 'original-map' }
}
function Set-WikiDriveLabel($Unc, $Text) { }
function Open-WikiDriveFolder($Letter) { }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    if ($Path -eq '/api/drive/devices') { return $global:Credential }
    $global:Calls += $Path
    if ($global:FailedStep -eq 'revoke') { throw 'original-revoke' }
    return @{ revoked = $true; pending = ($global:FailedStep -eq 'pending') }
}
$status = @{ server = 'files.example.test'; unc = '\\files.example.test\wikis'; wikis = @();
    devices = @(@{ id = 'old'; name = 'BEFORE-RENAME'; revoked = $false }) }
$failure = $null
try { Connect-WikiDrive 'synthetic' $status 'RENAMED' } catch { $failure = $_ }
$record = Get-WikiDriveRecord
if (-not $failure -or $global:Credential.password) { throw 'Failure or password clearing was lost.' }
if ($global:FailedStep -ne 'pending' -and $failure.Exception.Message -ne "original-$($global:FailedStep)") {
    throw 'First failure was replaced.'
}
if ($global:FailedStep -eq 'save') {
    if ($record.device -ne 'old' -or 'delete' -in $global:Calls -or 'unmap' -in $global:Calls -or
        '/api/drive/devices/old/revoke' -in $global:Calls) { throw 'Healthy prior connection changed.' }
} elseif ($global:FailedStep -in @('map', 'record')) {
    if (-not $record.cleanup_only -or $record.device -ne 'new' -or 'delete' -notin $global:Calls -or
        '/api/drive/devices/new/revoke' -notin $global:Calls -or
        '/api/drive/devices/old/revoke' -notin $global:Calls) { throw 'Failed replacement was forgotten.' }
} else {
    if ($record.device -ne 'new' -or $record.cleanup_only -or
        ($record.pending_revocations -join '|') -ne 'old') { throw 'Old ID lost before confirmation.' }
    $status.devices += @{ id = 'new'; revoked = $false }
    $global:Calls = @()
    try { Connect-WikiDrive 'synthetic' $status 'RENAMED' } catch { }
    if ('save' -in $global:Calls -or ($global:Calls -join '|') -ne '/api/drive/devices/old/revoke') {
        throw 'New device issued before pending cleanup.'
    }
}
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_disconnect_record_write_failure_preserves_first_cleanup_error_and_ids(tmp_path):
    result = run_helper_probe(tmp_path, r"""
Set-WikiDriveRecord @{ device = 'mine'; unc = '\\files.example.test\wikis'; target = 'files.example.test';
    pending_revocations = @('older'); cleanup_only = $false }
$global:OriginalWrite = ${function:Set-WikiDriveRecord}
$global:Writes = 0
function Set-WikiDriveRecord($Record) {
    $global:Writes++
    if ($global:Writes -eq 2) { throw 'secondary-record-error' }
    & $global:OriginalWrite $Record
}
$global:Calls = @()
function Dismount-WikiDriveShares { throw 'original-unmap' }
function Remove-WikiDriveCredential { $global:Calls += 'credential' }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    $global:Calls += $Path
    return @{ revoked = $true; pending = $true }
}
$status = @{ devices = @(@{ id = 'mine' }, @{ id = 'older' }) }
$failure = $null
try { Disconnect-WikiDrive 'synthetic' $status 'RENAMED' } catch { $failure = $_ }
$record = Get-WikiDriveRecord
if (-not $failure -or $failure.Exception.Message -ne 'original-unmap' -or -not $record.cleanup_only -or
    $record.device -ne 'mine' -or ($record.pending_revocations -join '|') -ne 'older' -or
    ($global:Calls -join '|') -ne 'credential|/api/drive/devices/mine/revoke|/api/drive/devices/older/revoke') {
    throw 'Retry IDs, cleanup attempts or first error were lost.'
}
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_interrupted_setup_resumes_all_recorded_ids_before_new_enrollment(tmp_path):
    result = run_helper_probe(tmp_path, r"""
Set-WikiDriveRecord @{ device = 'new'; unc = '\\files.example.test\wikis'; target = 'files.example.test';
    pending_revocations = @('old'); cleanup_only = $true }
$global:Calls = @()
function Dismount-WikiDriveShares { }
function Remove-WikiDriveCredential { }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    $global:Calls += $Path
    if ($Path -eq '/api/drive/devices') { throw 'A replacement was issued.' }
    return @{ revoked = $true; pending = $true }
}
$status = @{ devices = @(@{ id = 'new'; name = 'BEFORE-RENAME' }, @{ id = 'old'; name = 'LAPTOP' }) }
$failure = $null
try { Connect-WikiDrive 'synthetic' $status 'RENAMED' } catch { $failure = $_ }
$record = Get-WikiDriveRecord
if (-not $failure -or $failure.Exception.Message -notlike 'Finish pending disconnect*' -or
    ($record.pending_revocations -join '|') -ne 'new|old' -or
    ($global:Calls -join '|') -ne '/api/drive/devices/new/revoke|/api/drive/devices/old/revoke') {
    throw 'Interrupted setup was forgotten or replaced.'
}
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
@pytest.mark.parametrize("write_failure", ["initial", "persistent"])
def test_initial_record_write_failure_still_attempts_all_disconnect_cleanup(tmp_path, write_failure):
    result = run_helper_probe(tmp_path, "$global:WriteFailure = '" + write_failure + "'\n" + r"""
Set-WikiDriveRecord @{ device = 'mine'; unc = '\\files.example.test\wikis'; target = 'files.example.test';
    pending_revocations = @('older'); cleanup_only = $false }
$global:OriginalWrite = ${function:Set-WikiDriveRecord}
$global:Writes = 0
function Set-WikiDriveRecord($Record) {
    $global:Writes++
    if ($global:Writes -eq 1 -or $global:WriteFailure -eq 'persistent') { throw 'original-record-write' }
    & $global:OriginalWrite $Record
}
$global:Calls = @()
function Dismount-WikiDriveShares { $global:Calls += 'unmap'; throw 'secondary-unmap' }
function Remove-WikiDriveCredential { $global:Calls += 'credential'; throw 'secondary-credential' }
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    $global:Calls += $Path
    return @{ revoked = $true; pending = $true }
}
$status = @{ devices = @(@{ id = 'mine' }, @{ id = 'older' }) }
$failure = $null
try { Disconnect-WikiDrive 'synthetic' $status 'RENAMED' } catch { $failure = $_ }
$record = Get-WikiDriveRecord
if (-not $failure -or $failure.Exception.Message -ne 'original-record-write' -or $record.device -ne 'mine' -or
    'older' -notin @($record.pending_revocations) -or
    ($global:Calls -join '|') -ne 'unmap|credential|/api/drive/devices/mine/revoke|/api/drive/devices/older/revoke') {
    throw 'Initial persistence failure skipped cleanup, lost recorded IDs or replaced the first error.'
}
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_error_body_falls_back_to_response_stream_when_error_details_empty(tmp_path):
    result = run_helper_probe(tmp_path, r"""
$bytes = [Text.Encoding]::UTF8.GetBytes('{"error":"authorization_pending"}')
$stream = New-Object System.IO.MemoryStream (,$bytes)
$stream.Position = $stream.Length
$response = [pscustomobject]@{ _stream = $stream }
$response | Add-Member -MemberType ScriptMethod -Name GetResponseStream -Value { return $this._stream }
$err = [pscustomobject]@{ ErrorDetails = $null; Exception = [pscustomobject]@{ Response = $response } }
$detail = Get-WikiDriveErrorBody $err
if (-not $detail -or $detail.error -ne 'authorization_pending') {
    throw 'Fallback response stream was not parsed.'
}
if ($stream.CanRead) {
    throw 'Response stream was not disposed.'
}

$nullResp = [pscustomobject]@{ ErrorDetails = $null; Exception = [pscustomobject]@{ Response = $null } }
if ($null -ne (Get-WikiDriveErrorBody $nullResp)) { throw 'Null response should return null.' }

$nullStreamResp = [pscustomobject]@{}
$nullStreamResp | Add-Member -MemberType ScriptMethod -Name GetResponseStream -Value { return $null }
$nullStreamErr = [pscustomobject]@{ ErrorDetails = $null; Exception = [pscustomobject]@{ Response = $nullStreamResp } }
if ($null -ne (Get-WikiDriveErrorBody $nullStreamErr)) { throw 'Null stream should return null.' }

$badBytes = [Text.Encoding]::UTF8.GetBytes('not-json')
$badStream = New-Object System.IO.MemoryStream (,$badBytes)
$badResp = [pscustomobject]@{ _stream = $badStream }
$badResp | Add-Member -MemberType ScriptMethod -Name GetResponseStream -Value { return $this._stream }
$badErr = [pscustomobject]@{ ErrorDetails = $null; Exception = [pscustomobject]@{ Response = $badResp } }
if ($null -ne (Get-WikiDriveErrorBody $badErr)) { throw 'Invalid JSON should return null.' }
if ($badStream.CanRead) { throw 'Invalid JSON stream was not disposed.' }
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is required")
def test_invoke_wiki_drive_net_sets_continue_error_action_locally():
    import re
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "src/wiki_hub/drive_windows.ps1"
    text = script.read_text(encoding="utf-8")
    match = re.search(r"function Invoke-WikiDriveNet\b.*?^\}", text, re.MULTILINE | re.DOTALL)
    assert match is not None
    body = match.group(0)
    assert "$ErrorActionPreference = 'Continue'" in body or '$ErrorActionPreference = "Continue"' in body
