"""Executable enforcement of documented MCP, configuration, and doc-link invariants."""
from __future__ import annotations

import asyncio
import importlib.util
import re
from dataclasses import fields
from pathlib import Path

from wiki_hub.config import Settings
from wiki_hub.mcp import create_mcp

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_MCP_TOOLS: dict[str, str] = {
    "list": "read",
    "pages": "read",
    "search": "read",
    "read": "read",
    "extract": "read",
    "upload_link": "write",
    "ingest": "write",
    "maintain": "undo",
    "refile": "undo",
    "jobs": "read",
    "ingest_status": "read",
    "undo_ingest": "undo",
    "history": "read",
    "session_open": "write",
    "session_list": "read",
    "session_stop": "write",
    "session_resume": "write",
    "session_conversation": "write",
    "session_status": "read",
    "session_submit": "write",
    "session_events": "read",
    "session_cancel": "write",
}

FORBIDDEN_MCP_OPERATIONS = ("delete", "purge", "short_name", "rename", "share", "unshare", "suspend", "agent")
SECRET_SETTINGS_FIELDS = (
    "gateway_bearer_tokens",
    "web_client_secret",
    "web_session_key",
    "directory_api_key",
    "forgejo_password",
)

MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)")


def _list_tools(tool_prefix: str) -> dict[str, object]:
    mcp = create_mcp(service=None, tool_prefix=tool_prefix)
    tools = asyncio.run(mcp.list_tools())
    return {tool.name: tool for tool in tools}


def test_mcp_tool_catalog_annotations_and_exclusions() -> None:
    """Enforce direct (/mcp) and gateway (/gateway/mcp) tool sets, hints, and admin exclusions."""
    for prefix in ("wiki_", ""):
        tools = _list_tools(prefix)
        expected_names = {prefix + name for name in EXPECTED_MCP_TOOLS}
        assert set(tools) == expected_names

        for base_name, kind in EXPECTED_MCP_TOOLS.items():
            tool = tools[prefix + base_name]
            annotations = tool.annotations
            assert annotations is not None
            if kind == "read":
                assert annotations.read_only_hint is True
                assert annotations.destructive_hint is False
            elif kind == "write":
                assert annotations.read_only_hint is False
                assert annotations.destructive_hint is False
            elif kind == "undo":
                assert annotations.read_only_hint is False
                assert annotations.destructive_hint is True
                assert annotations.idempotent_hint is False

        for name in tools:
            for forbidden in FORBIDDEN_MCP_OPERATIONS:
                assert forbidden not in name, f"MCP must not expose {forbidden!r} tool: {name}"


def test_mcp_parameter_schemas_enforce_documented_bounds() -> None:
    """Enforce documented job_id, submission_id, and instructions bounds in MCP tool schemas."""
    tools = _list_tools("wiki_")

    undo_props = tools["wiki_undo_ingest"].parameters["properties"]
    assert undo_props["job_id"]["minLength"] == 32
    assert undo_props["job_id"]["maxLength"] == 32
    assert undo_props["job_id"]["pattern"] == r"^[0-9a-f]{32}$"

    maintain_props = tools["wiki_maintain"].parameters["properties"]
    assert maintain_props["instructions"]["minLength"] == 1
    assert maintain_props["instructions"]["maxLength"] == 4000
    assert maintain_props["submission_id"]["maxLength"] == 128

    upload_props = tools["wiki_upload_link"].parameters["properties"]
    assert upload_props["filename"]["maxLength"] == 120
    assert upload_props["instructions"]["maxLength"] == 4000


def test_settings_defaults_feature_flags_and_secret_redaction() -> None:
    """Enforce documented default limits, disabled feature flags, scope isolation, and repr redaction."""
    defaults = Settings()
    assert defaults.dav_enabled is False
    assert defaults.workspace_sessions_enabled is False
    assert defaults.workspace_sessions is False
    assert defaults.drive_enabled is False
    assert defaults.upload_limit == 32 * 1024 * 1024
    assert defaults.upload_request_limit == 44_870_316
    assert defaults.max_pending_jobs == 32
    assert defaults.failed_workspace_retention_seconds == 86_400
    assert defaults.max_retained_workspaces == 5
    assert defaults.drive_daily_ingests == 30

    # Dedicated desktop OIDC client omits wiki:access for audience isolation; fallback includes it.
    dedicated = Settings(dav_oidc_client_id="OpenCloudDesktop")
    assert dedicated.effective_dav_oidc_scopes == ("openid", "offline_access")
    fallback = Settings(dav_oidc_client_id="")
    assert fallback.effective_dav_oidc_scopes == ("openid", "offline_access", "wiki:access")

    # Drive requires all three of drive_dir, drive_control_dir, drive_server.
    assert Settings(drive_dir=Path("/tmp/d"), drive_control_dir=Path("/tmp/c")).drive_enabled is False
    assert Settings(
        drive_dir=Path("/tmp/d"), drive_control_dir=Path("/tmp/c"), drive_server="smb.example.test"
    ).drive_enabled is True

    # Secret fields must never appear in Settings repr().
    field_map = {f.name: f for f in fields(Settings)}
    for secret_field in SECRET_SETTINGS_FIELDS:
        assert field_map[secret_field].repr is False
    populated = Settings(
        gateway_bearer_tokens="synthetic-secret-token",
        web_client_secret="synthetic-web-secret",
        web_session_key="synthetic-session-key",
        directory_api_key="synthetic-dir-key",
        forgejo_password="synthetic-git-password",
    )
    rendered = repr(populated)
    for marker in (
        "synthetic-secret-token",
        "synthetic-web-secret",
        "synthetic-session-key",
        "synthetic-dir-key",
        "synthetic-git-password",
    ):
        assert marker not in rendered


def test_documentation_relative_links_resolve() -> None:
    """Ensure AGENTS.md, README.md, and docs/**/*.md contain no broken relative links."""
    doc_files = [ROOT / "AGENTS.md", ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]
    broken: list[str] = []
    for doc in doc_files:
        text = doc.read_text(encoding="utf-8")
        for match in MARKDOWN_LINK_RE.finditer(text):
            target = match.group(1)
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part:
                continue
            resolved = (doc.parent / path_part).resolve()
            if not resolved.exists():
                broken.append(f"{doc.relative_to(ROOT)} -> {target}")
    assert not broken, f"Broken relative documentation links: {broken}"


def test_public_export_required_docs_exist() -> None:
    """Keep all files required by publish/check.py present in source and exported trees."""
    publish_check = ROOT / "publish" / "check.py"
    if publish_check.is_file():
        spec = importlib.util.spec_from_file_location("publish_check", publish_check)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    for name in ("AGENTS.md", "README.md", "docs/self-hosting.md", "docs/clients.md", "docs/ingest-runner.md"):
        assert (ROOT / name).is_file(), f"Required distribution file missing: {name}"
