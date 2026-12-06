"""Secret-free Windows setup downloads. The browser never enrolls a device."""

import base64
import hashlib
from importlib.resources import files
from urllib.parse import urlsplit


def windows_script(server, action):
    script = files("wiki_hub").joinpath("drive_windows.ps1").read_text()
    return script.replace("__WIKI_SERVER__", server.replace("'", "''")).replace("__WIKI_ACTION__", action)


def windows_launcher(server, action, script):
    parsed = urlsplit(server)
    if (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in
                                          ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("The Windows download requires an HTTPS Wiki Hub address.")
    # The URL is encoded as data, never interpolated into a cmd.exe command.
    # Pin the downloaded script so a deployment between download/open fails closed.
    address = (server + "/drive/windows?format=script&action=" + action).replace("'", "''")
    digest = hashlib.sha256(script.encode()).hexdigest()
    command = """$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor
        [Net.SecurityProtocolType]::Tls12
    Write-Host 'Opening Wiki Hub. Approve this computer in your browser when asked.'
    $response = Invoke-WebRequest -Uri '__ADDRESS__' -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 30
    if ($response.Headers['Content-Type'] -notlike 'text/plain*') { throw 'Unexpected connection helper format.' }
    $text = [string]$response.Content
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($text))
        $actual = [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
    }
    finally { $sha.Dispose() }
    if ($actual -ne '__DIGEST__') {
        throw 'The connection helper changed. Download a fresh copy from Wiki Hub and open that instead.'
    }
    & ([scriptblock]::Create($text))
} catch {
    Write-Host ('Wiki setup could not finish: ' + $_.Exception.Message) -ForegroundColor Red
}
Write-Host ''
Write-Host 'You can close this window. Your result is shown above.'
""".replace("__ADDRESS__", address).replace("__DIGEST__", digest)
    encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    invocation = ('"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
                  "-NoLogo -NoProfile -NoExit -EncodedCommand " + encoded)
    if len(invocation) > 8000:
        raise ValueError("This Wiki Hub address is too long for the Windows launcher. Use PowerShell instead.")
    return ("@echo off\r\nrem Wiki Hub: open this file to approve your drive connection.\r\n"
            + invocation + "\r\n")
