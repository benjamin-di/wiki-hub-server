"""Synthetic build identity, HTML and native SDK checks; no external services."""

import io
import json
import logging
import logging.config
import re
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastmcp import Client
from mcp.types import SERVER_INFO_META_KEY
from rich.console import Console
from rich.logging import RichHandler

from wiki_hub import __version__
from wiki_hub.build_identity import IDENTITY, BuildIdentity, read_identity, write_identity
from wiki_hub.log_identity import IdentityFormatter, identify_handlers, instance, uvicorn_log_config
from wiki_hub.mcp import create_mcp
from wiki_hub.server import create_app

REVISION = "a1" * 20


@pytest.mark.parametrize("revision", [REVISION, "B2" * 32])
def test_build_input_normalization_and_offline_runtime(tmp_path, monkeypatch, revision):
    project, metadata = tmp_path / "pyproject.toml", tmp_path / "build.json"
    project.write_text('[project]\nversion = "3.0.0"\n')
    write_identity("v3.0.0", revision, project=project, output=metadata)
    monkeypatch.setenv("VERSION", "9.9.9")
    monkeypatch.setenv("VCS_REF", "c" * 40)
    monkeypatch.setenv("WIKI_BUILD_VERSION", "8.8.8")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("Identity must stay offline"))
    assert read_identity("3.0.0", metadata) == BuildIdentity("3.0.0", revision.lower())
    assert json.loads(metadata.read_text()) == asdict(BuildIdentity("3.0.0", revision.lower()))


@pytest.mark.parametrize("version,revision", [
    ("3.0.1", REVISION), ("unknown", REVISION), ("3.0.0\n", REVISION),
    ("3.0.0", "unknown"), ("3.0.0", "a" * 12), ("3.0.0", "z" * 40), ("3.0.0", "a" * 41),
])
def test_build_refuses_missing_or_conflicting_inputs(tmp_path, version, revision):
    project, metadata = tmp_path / "pyproject.toml", tmp_path / "build.json"
    project.write_text('[project]\nversion = "3.0.0"\n')
    with pytest.raises(ValueError):
        write_identity(version, revision, project=project, output=metadata)
    assert not metadata.exists()


def test_missing_metadata_is_explicit_and_corrupt_metadata_fails(tmp_path):
    path = tmp_path / "identity.json"
    assert read_identity("dev", path) == BuildIdentity("dev", "unknown")
    assert read_identity("3.0.0", path).source_revision == "unknown"
    path.write_text("{broken}")
    with pytest.raises(ValueError, match="Invalid application build identity"):
        read_identity("3.0.0", path)
    path.write_text(json.dumps(asdict(BuildIdentity("2.0.0", REVISION))))
    with pytest.raises(ValueError, match="conflicts"):
        read_identity("3.0.0", path)


async def test_common_footer_in_signin_helper_and_error_pages(settings, service, monkeypatch):
    from wiki_hub import web

    identity = BuildIdentity("3.0.0", REVISION)
    monkeypatch.setattr(web, "IDENTITY", identity)
    drive = replace(settings, drive_dir=Path("/unused"), drive_control_dir=Path("/unused-control"),
                    drive_server="drive.example.test")
    app = create_app(drive, service)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        for path in ("/", "/auth/login", "/drive/windows?format=page"):
            response = await client.get(path)
            assert response.status_code == 200
            assert f"Wiki Hub {__version__} · {REVISION[:12]}" in response.text
            assert f'title="Source revision: {REVISION}"' in response.text
            assert f"Source revision <code>{REVISION}</code>" in response.text
        app.state.web.enabled = True
        monkeypatch.setattr(app.state.web, "principal", AsyncMock(side_effect=RuntimeError("private details")))
        response = await client.get("/")
        assert response.status_code == 503 and REVISION[:12] in response.text
        assert "private details" not in response.text
        health = (await client.get("/health")).json()
        assert health == {"status": "healthy", **asdict(IDENTITY)}


def test_footer_escapes_all_identity_fields(settings, service):
    app = create_app(settings, service)
    app.state.web.templates.globals.update(version='<img src=x onerror="x">', source_revision='" onmouseover="x',
                                           short_revision="<script>x</script>")
    html = app.state.web.render("error", message="Synthetic error").body.decode()
    assert '<img src=x' not in html and '<script>x</script>' not in html
    assert '&lt;img src=x onerror=&#34;x&#34;&gt;' in html
    assert 'Source revision: &#34; onmouseover=&#34;x' in html


@pytest.mark.parametrize("rich", [False, True])
def test_independent_debug_sink_keeps_filter_and_formatter_redaction(rich):
    output = io.StringIO()

    class Redact(logging.Formatter):
        def format(self, record):
            return super().format(record).replace("synthetic-secret", "[redacted]")

    logger = logging.getLogger("fastmcp.identity_test")
    handler = (RichHandler(console=Console(file=output, width=160), show_time=False, show_level=False, show_path=False)
               if rich else logging.StreamHandler(output))
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(Redact("%(levelname)s %(message)s"))
    handler.addFilter(lambda record: "filtered" not in record.getMessage())
    previous = logger.handlers, logger.level, logger.propagate
    logger.handlers, logger.propagate = [handler], False
    logger.setLevel(logging.DEBUG)
    try:
        identify_handlers()
        identify_handlers()
        assert logger.level == logging.DEBUG and logger.handlers[0].level == logging.DEBUG
        logger.debug("synthetic-secret\nsecond line")
        logger.error("filtered")
        line = output.getvalue()
        assert "DEBUG [redacted]" in line and "synthetic-secret" not in line and "filtered" not in line
        for key, value in {**asdict(IDENTITY), "instance": instance()}.items():
            assert f"{key}={value}" in line
        assert line.count("service=") == 2
        assert all(f"source_revision={IDENTITY.source_revision}" in part for part in line.splitlines())
    finally:
        logger.handlers, logger.level, logger.propagate = previous


def test_uvicorn_startup_and_access_formatters_preserve_sdk_formatting():
    config = uvicorn_log_config()
    for name, args in (("default", ()), ("access", ("127.0.0.1", "GET", "/health", "1.1", 200))):
        options = config["formatters"][name].copy()
        formatter = options.pop("()")(**options)
        assert isinstance(formatter, IdentityFormatter)
        record = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1,
                                   '%s - "%s %s HTTP/%s" %s' if args else "Server started", args, None)
        line = formatter.format(record)
        assert f"source_revision={IDENTITY.source_revision}" in line
        assert f"instance={instance()}" in line and "INFO:" in line
        assert ("GET /health HTTP/1.1" if args else "Server started") in line


def test_message_only_sdk_formatter_keeps_severity_after_redaction():
    class Redact(logging.Formatter):
        def format(self, record):
            return record.getMessage().replace("private-sentinel", "[redacted]")

    formatter = IdentityFormatter(Redact())
    for level in (logging.WARNING, logging.ERROR):
        record = logging.LogRecord("fastmcp", level, __file__, 1, "identical private-sentinel", (), None)
        text = formatter.format(record)
        assert f"level={logging.getLevelName(level)} " in text
        assert "identical [redacted]" in text and "private-sentinel" not in text


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_native_mcp_product_identity_in_both_sdk_eras(service, mode):
    async with Client(create_mcp(service, subject_provider=lambda: "owner"), mode=mode) as client:
        assert client.server_info.name == "wiki-hub"
        assert client.server_info.version == __version__
        result = await client.list_tools_mcp()
        if mode == "legacy":
            assert client.initialize_result.server_info.version == __version__
            assert not result.meta or SERVER_INFO_META_KEY not in result.meta
        else:
            assert client.protocol_version == "2026-07-28"
            assert result.meta[SERVER_INFO_META_KEY]["name"] == "wiki-hub"
            assert result.meta[SERVER_INFO_META_KEY]["version"] == __version__


def test_real_stdio_keeps_native_json_and_complete_stderr_identity():
    program = """from wiki_hub import log_identity
from wiki_hub.build_identity import BuildIdentity
from wiki_hub.mcp import create_mcp
# Model a baked source stamp without changing the source checkout's metadata.
log_identity.IDENTITY = BuildIdentity(log_identity.IDENTITY.version, 'a1' * 20)
log_identity.configure_logging()
create_mcp(object(), subject_provider=lambda: 'synthetic').run(transport='stdio', show_banner=False)
"""
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "synthetic-test", "version": "1.0.0"}}}
    completed = subprocess.run([sys.executable, "-c", program], input=json.dumps(request) + "\n",
                               text=True, capture_output=True, timeout=30, check=True)
    responses = [json.loads(line) for line in completed.stdout.splitlines()]
    assert len(responses) == 1 and responses[0]["id"] == 1
    assert responses[0]["result"]["serverInfo"] == {"name": "wiki-hub", "version": __version__}
    lines = completed.stderr.splitlines()
    assert lines and any("Starting MCP server" in line for line in lines)
    instances = set()
    for line in lines:
        match = re.match(r"service=wiki-hub version=" + re.escape(__version__)
                         + r" source_revision=" + REVISION
                         + r" instance=([a-f0-9]{32}) ", line)
        assert match, line
        instances.add(match[1])
    assert len(instances) == 1
