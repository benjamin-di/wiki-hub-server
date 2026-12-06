"""Rendering and structure checks for Wiki Hub's Connect suite UI across all templates."""

from importlib.resources import files

from jinja2 import Environment, FileSystemLoader, select_autoescape

from wiki_hub import __version__
from wiki_hub.web import DESCRIPTIONS, LABELS
from wiki_hub.web_markdown import render_markdown


def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(files("wiki_hub").joinpath("web/templates"))),
        autoescape=select_autoescape(["html"]),
    )
    env.globals.update(
        labels=LABELS,
        descriptions=DESCRIPTIONS,
        version=__version__,
        source_revision="0123456789abcdef0123456789abcdef01234567",
        short_revision="0123456789ab",
        hosted_sessions=True,
    )
    return env


def _common(current="wikis", person_name="Alex Example", instance_owner=True):
    return {
        "person": {"subject": "sub-alex", "name": person_name, "email": "alex@example.com", "username": "alex"},
        "csrf": "csrf-token-value",
        "instance_owner": instance_owner,
        "current": current,
        "conversation_scope": "scope-hash",
        "drive_enabled": True,
        "dav_enabled": True,
        "dav_oidc_client_id": "opencloud-desktop",
    }


def _wiki(**overrides):
    base = {
        "slug": "team-handbook",
        "short_name": "team-handbook",
        "name_version": 2,
        "title": "Team Handbook",
        "label": "Team Handbook",
        "owner": {"name": "Alex Example"},
        "is_owner": True,
        "shared_count": 2,
        "status": "ready",
        "role": "admin",
        "archived": False,
        "state_label": "Ready",
        "manage": True,
        "can_delete": True,
        "private": False,
        "read_only": False,
        "local_copies": True,
    }
    base.update(overrides)
    return base


def test_app_css_defines_connect_suite_tokens():
    css = files("wiki_hub").joinpath("web/static/app.css").read_text(encoding="utf-8")
    for token in (
        "--bg: #f6f5f2;",
        "--surface: #ffffff;",
        "--primary: #17191d;",
        "--accent: #1f5fbf;",
        "@media (prefers-color-scheme: dark)",
        "--bg: #0d0e10;",
        ".suite-bar",
        ".suite-mark",
        ".markdown-body",
    ):
        assert token in css


def test_signed_out_and_error_pages_omit_account_chrome_and_escape_messages():
    env = _env()
    signed_out = env.get_template("signin.html").render(enabled=True, return_to="%2F")
    assert 'class="app-header suite-bar"' in signed_out
    assert 'class="suite-mark"' in signed_out
    assert 'id="logout"' not in signed_out
    assert 'class="app-nav"' not in signed_out
    assert 'href="/auth/login?return_to=%2F"' in signed_out

    unconfigured = env.get_template("signin.html").render(enabled=False)
    assert "Browser sign-in needs configuration" in unconfigured
    assert 'id="logout"' not in unconfigured

    error_html = env.get_template("error.html").render(message="<script>alert(1)</script>")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in error_html
    assert "<script>alert(1)</script>" not in error_html
    assert 'id="logout"' not in error_html
    assert 'class="app-nav"' not in error_html


def test_home_and_wiki_pages_render_suite_chrome_badges_and_escapes():
    env = _env()
    xss_name = 'Sam <script>alert("x")</script>'
    wikis = [
        _wiki(),
        _wiki(
            slug="archived-notes",
            title="Archived Notes",
            label="Archived Notes",
            status="archived",
            state_label="Archived",
            archived=True,
            read_only=True,
        ),
        _wiki(
            slug="importing-notes",
            title="Importing Notes",
            label="Importing Notes",
            status="importing",
            state_label="Importing…",
            read_only=True,
        ),
    ]
    home = env.get_template("home.html").render(
        wikis=wikis,
        starter_pending=False,
        show_desktop_banner=True,
        **_common("wikis", person_name=xss_name),
    )
    assert 'class="app-header suite-bar"' in home
    assert 'id="logout"' in home
    assert "Sign out" in home
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in home
    assert "<script>alert" not in home
    assert 'class="desktop-banner"' in home
    assert 'id="create-form"' in home
    assert "pill-warning" in home

    empty_home = env.get_template("home.html").render(
        wikis=[], starter_pending=True, show_desktop_banner=False, **_common("wikis")
    )
    assert "Your first wiki starts here." in empty_home
    assert "Starter wiki setup is incomplete." in empty_home

    md_html = render_markdown(
        "# Heading\n\n> Quote\n\n| A | B |\n| - | - |\n| 1 | 2 |\n",
        "team-handbook",
        "wiki/index.md",
    )
    wiki_page = env.get_template("wiki.html").render(
        wiki=_wiki(),
        upload_limit=32 * 1024 * 1024,
        update_index_default=True,
        index_html=md_html,
        wiki_pages=[{"path": "wiki/index.md", "title": "Team Handbook"}],
        output_files=[{"path": "output/report.pdf", "title": "report.pdf", "readable": False}],
        reference_files=[{"path": "reference/source.txt", "title": "source.txt"}],
        **_common("wikis"),
    )
    assert 'id="rename-form"' in wiki_page
    assert 'id="source-form"' in wiki_page
    assert 'id="conversation-form"' in wiki_page
    assert "markdown-body" in wiki_page

    reader = env.get_template("page_view.html").render(
        wiki=_wiki(),
        path="wiki/guide.md",
        revision="abcdef1234567890",
        rendered_html=md_html,
        raw_content=None,
        **_common("wikis"),
    )
    assert "abcdef123456" in reader
    assert "markdown-body" in reader


def test_access_settings_agents_and_connections_render_badges_and_forms():
    env = _env()
    access_html = env.get_template("access.html").render(
        wiki=_wiki(),
        access={
            "owner": "sub-alex",
            "owner_profile": {"name": "Alex Example", "email": "alex@example.com", "username": "alex"},
            "grants": [
                {
                    "subject": "sub-sam",
                    "role": "write",
                    "pending": True,
                    "profile": {"name": "Sam Example", "email": "sam@example.com", "username": "sam"},
                }
            ],
        },
        available_agents=[{"id": "agent:1", "name": "Summary Bot"}],
        directory=True,
        **_common("wikis"),
    )
    assert 'id="access-page"' in access_html
    assert 'id="add-form"' in access_html
    assert 'id="agent-share-form"' in access_html
    assert "pill-warning" in access_html

    settings_html = env.get_template("settings.html").render(
        wiki=_wiki(),
        copies={"local_copies": True, "pending": True},
        archive={"status": "ready", "pending": False},
        **_common("wikis"),
    )
    assert 'id="short-name-form"' in settings_html
    assert 'data-endpoint="/ui/api/wikis/team-handbook/settings"' in settings_html
    assert 'data-endpoint="/ui/api/wikis/team-handbook/archive"' in settings_html
    assert 'data-action="trash"' in settings_html
    assert "pill-success" in settings_html

    agents_html = env.get_template("agents.html").render(
        authorized_apps_url="https://id.example.com/settings/apps",
        agents=[],
        active_agents=[
            {
                "id": "agent:1",
                "name": "Notes Worker",
                "credential_type": "workload",
                "purpose": "Files daily meeting notes",
                "last_seen": "2026-11-27T08:00:00Z",
                "created": "2026-11-01T08:00:00Z",
                "stale_days": None,
                "wikis": [{"slug": "team-handbook", "title": "Team Handbook", "role": "contribute"}],
                "grant_summary": "1 wiki · Contributor",
            }
        ],
        pending_revocations=[
            {
                "id": "agent:2",
                "name": "Old Sync",
                "credential_type": "local",
                "purpose": "",
                "created": "2026-10-01T08:00:00Z",
            }
        ],
        revoked_agents=[],
        agents_with_access_count=1,
        inactive_agents_count=0,
        apps=[
            {
                "client_id": "wiki-web",
                "display_name": "Wiki Hub Web",
                "show_client_id": True,
                "is_current_web": True,
                "transport": "oauth",
                "last_seen": "2026-11-27T08:04:00Z",
            }
        ],
        **_common("agents"),
    )
    assert "pill-success" in agents_html
    assert "pill-warning" in agents_html
    assert "pill-accent" in agents_html
    assert 'data-endpoint="/ui/api/agents/agent:1/revoke"' in agents_html

    connections_html = env.get_template("connections.html").render(
        enabled=True,
        devices=[],
        active_devices=[
            {
                "id": "dev-1",
                "name": "Workstation",
                "account": "wiki_101",
                "pending": False,
                "connected": True,
                "last_seen": "2026-11-27T08:00:00Z",
                "created": "2026-11-01T08:00:00Z",
            }
        ],
        pending_revocations=[],
        revoked_devices=[],
        connected_count=1,
        max_devices=10,
        file_server="available",
        origin="https://wiki.example.com",
        recipient="sub-alex",
        drive=type("Drive", (), {"drive_server": "files.example.com", "drive_share": "wikis"})(),
        recipient_profile={"name": "Alex Example"},
        desktop_app={"last_seen": "2026-11-27T08:04:00Z"},
        authorized_apps_url="https://id.example.com/settings/apps",
        **_common("connections"),
    )
    assert "File server online" in connections_html
    assert "Connected" in connections_html
    assert 'data-endpoint="/ui/api/devices"' in connections_html
    assert "https://wiki.example.com/mcp" in connections_html


def test_remaining_templates_render_cleanly():
    env = _env()
    trash_html = env.get_template("trash.html").render(
        wikis=[
            {
                "slug": "old-notes",
                "title": "Old Notes",
                "label": "Old Notes",
                "status": "trashed",
                "pending": False,
                "purge_time": "2026-12-27T00:00:00+00:00",
                "days_remaining": 30,
                "can_restore": True,
            }
        ],
        **_common("trash"),
    )
    assert 'data-action="restore"' in trash_html
    assert 'data-action="purge"' in trash_html

    attempts_html = env.get_template("creation_attempts.html").render(
        attempts=[
            {
                "wiki": "draft-wiki",
                "status": "interrupted",
                "created": "2026-11-26T10:00:00Z",
                "retired_at": None,
                "title": "Draft Wiki",
                "purpose": "Testing",
                "repo_owner": "wiki-hub-system",
                "repo_id": None,
                "backend_outcome": "timeout",
                "cleanup_notice": "Inspect before retiring.",
            }
        ],
        **_common("creation-attempts"),
    )
    assert 'class="retire-creation-form"' in attempts_html
    assert "pill-warning" in attempts_html

    admin_html = env.get_template("administration.html").render(
        people=[
            {
                "subject": "sub-alex",
                "name": "Alex Example",
                "email": "alex@example.com",
                "username": "alex",
                "status": {"suspended": False, "pending": False},
                "copies": {"local_copies": True, "pending": False},
            },
            {
                "subject": "sub-sam",
                "name": "Sam Example",
                "email": "sam@example.com",
                "username": "sam",
                "status": {"suspended": True, "pending": False},
                "copies": {"local_copies": False, "pending": False},
            },
        ],
        directory=True,
        **_common("administration"),
    )
    assert "pill-success" in admin_html
    assert "pill-danger" in admin_html
    assert 'data-endpoint="/ui/api/accounts/status"' in admin_html

    drive_status_html = env.get_template("drive_status.html").render(
        drops=[
            {
                "path": "raw/inbox/notes.pdf",
                "wiki": "team-handbook",
                "state": "Pending",
                "filed_path": "",
                "changed_pages": [],
                "reason": "Waiting for quiet window",
                "job": "",
                "can_ingest": True,
                "selector": "team-handbook:raw/inbox/notes.pdf",
            }
        ],
        selected=None,
        **_common("connections"),
    )
    assert 'action="/drive/status"' in drive_status_html
    assert 'name="csrf" value="csrf-token-value"' in drive_status_html
    assert "pill-warning" in drive_status_html

    desktop_html = env.get_template("desktop.html").render(
        origin="https://wiki.example.com",
        desktop_app={"last_seen": "2026-11-27T08:04:00Z"},
        authorized_apps_url="https://id.example.com/settings/apps",
        **_common("connections"),
    )
    assert "OpenCloud Desktop" in desktop_html
    assert 'data-os-tabs' in desktop_html

    windows_html = env.get_template("drive_windows.html").render(
        action="connect",
        server="https://wiki.example.com",
        command="irm 'https://wiki.example.com/drive/windows?format=script&action=connect' | iex",
        **_common("connections"),
    )
    assert "Wiki-Connect.cmd" in windows_html
