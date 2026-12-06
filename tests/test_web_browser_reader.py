"""Read-only browser wiki viewing, file browsing and XSS-safe Markdown tests (#111)."""

from starlette.testclient import TestClient
from test_web import sign_in

from wiki_hub.web import local_return
from wiki_hub.web_markdown import render_markdown

pytest_plugins = ["test_web"]


def push_files(service, slug, files, message="Add browser test files"):
    repo = service.git.repo(slug)
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    service.git.run(repo, "add", *files.keys())
    service.git.run(repo, "commit", "-m", message)
    service.git.run(repo, "push", "origin", "HEAD:main")


def test_render_markdown_escapes_html_and_blocks_unsafe_urls():
    md = (
        "# Heading\n\n"
        "<script>alert(1)</script>\n\n"
        "[Safe page](travel.md)\n"
        "[Bad js](javascript:alert(1))\n"
        "[External](https://example.com/docs)\n"
        "![Tracker](https://evil.example/pixel.png)\n"
    )
    html = render_markdown(md, "handbook", "wiki/index.md")
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert 'href="/wikis/handbook/view?path=wiki/travel.md"' in html
    assert 'href="javascript:' not in html and "<a href=\"javascript" not in html
    assert 'href="https://example.com/docs"' in html
    assert 'rel="noopener noreferrer"' in html
    assert "<img" not in html and "pixel.png" not in html and "[Tracker]" in html


def test_render_markdown_resolves_repo_root_content_dirs_and_suppresses_raw():
    md = (
        "[Ref doc](reference/doc.md)\n"
        "[Output report](output/report.md)\n"
        "[Wiki other](wiki/other.md)\n"
        "[Raw scan](raw/scan.pdf)\n"
        "[Relative sibling](travel.md)\n"
        "[Dot-slash ref](./reference/local.md)\n"
        "[Dot-dot ref](../reference/parent.md)\n"
    )
    html = render_markdown(md, "handbook", "wiki/index.md")
    assert 'href="/wikis/handbook/view?path=reference/doc.md"' in html
    assert 'href="/wikis/handbook/view?path=output/report.md"' in html
    assert 'href="/wikis/handbook/view?path=wiki/other.md"' in html
    assert "raw/scan.pdf" not in html
    assert 'href="/wikis/handbook/view?path=wiki/travel.md"' in html
    assert 'href="/wikis/handbook/view?path=wiki/reference/local.md"' in html
    assert 'href="/wikis/handbook/view?path=reference/parent.md"' in html

    nested = render_markdown(
        "[Root ref](reference/doc.md)\n[Root raw](raw/scan.pdf)\n[Parent](../sibling.md)\n",
        "handbook",
        "wiki/sub/page.md",
    )
    assert 'href="/wikis/handbook/view?path=reference/doc.md"' in nested
    assert "raw/scan.pdf" not in nested
    assert 'href="/wikis/handbook/view?path=wiki/sibling.md"' in nested


def test_browser_reads_wiki_index_and_navigates_pages(browser_app):
    app, identity = browser_app
    service = app.state.service
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, "owner").status_code == 303
        client.portal.call(service.create, "owner", "handbook", "Team Handbook")
        push_files(
            service,
            "handbook",
            {
                "wiki/index.md": (
                    "# Team Handbook\n\n"
                    "See [Travel guide](travel.md) and <img src=x onerror=alert(1)>.\n"
                ),
                "wiki/travel.md": "# Travel\n\nPrefers an aisle seat on long flights.\n",
                "output/checklist.txt": "Pack passport and charger.\n",
                "reference/abc123.txt": "Extracted receipt text for airline ticket.\n",
            },
        )
        overview = client.get("/wikis/handbook")
        assert overview.status_code == 200
        assert 'href="/wikis/handbook/view?path=wiki/travel.md"' in overview.text
        assert "onerror=alert(1)" not in overview.text or "&lt;img" in overview.text
        assert "output/checklist.txt" in overview.text
        assert "reference/abc123.txt" in overview.text
        assert 'action="/search"' not in overview.text

        travel = client.get("/wikis/handbook/view", params={"path": "wiki/travel.md"})
        assert travel.status_code == 200
        assert "Prefers an aisle seat on long flights." in travel.text
        assert 'action="/search"' not in travel.text

        output = client.get("/wikis/handbook/view", params={"path": "output/checklist.txt"})
        assert output.status_code == 200
        assert "Pack passport and charger." in output.text

        assert client.get("/search", params={"q": "aisle"}).status_code == 404


def test_browser_view_enforces_grants_and_archive_sealing(browser_app):
    app, identity = browser_app
    service = app.state.service
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, "owner").status_code == 303
        client.portal.call(service.create, "owner", "secret", "Secret Notes")
        push_files(service, "secret", {"wiki/index.md": "# Secret Notes\n\nConfidential zebra token.\n"})

        # Archive seals browser content views.
        client.portal.call(service.archive, "owner", "secret", True)
        sealed_overview = client.get("/wikis/secret")
        assert sealed_overview.status_code == 200
        assert "Confidential zebra token" not in sealed_overview.text
        assert client.get("/wikis/secret/view", params={"path": "wiki/index.md"}).status_code == 403

        # Reopen, then verify another user without a grant is refused.
        client.portal.call(service.archive, "owner", "secret", False)
        assert sign_in(client, app, identity, "reader").status_code == 303
        assert client.get("/wikis/secret/view", params={"path": "wiki/index.md"}).status_code == 403


def test_render_markdown_decodes_spaces_adds_heading_ids_and_wraps_tables():
    md = (
        "# Setup\n\n"
        "## Setup\n\n"
        "### Setup-1\n\n"
        "## access-page\n\n"
        "## md-setup\n\n"
        "## 安装\n\n"
        "[Space doc](my%20guide.md#setup)\n"
        "[Local jump](#setup)\n"
        "[Prefixed jump](#md-setup)\n"
        "[Unicode jump](#安装)\n\n"
        "| Col A | Col B |\n"
        "| --- | --- |\n"
        "| 1 | 2 |\n"
    )
    html = render_markdown(md, "handbook", "wiki/index.md")
    assert '<h1 id="md-setup">Setup</h1>' in html
    assert '<h2 id="md-setup-1">Setup</h2>' in html
    assert '<h3 id="md-setup-1-1">Setup-1</h3>' in html
    assert '<h2 id="md-access-page">access-page</h2>' in html
    assert '<h2 id="md-md-setup">md-setup</h2>' in html
    assert '<h2 id="md-安装">安装</h2>' in html
    assert 'id="access-page"' not in html
    assert 'href="/wikis/handbook/view?path=wiki/my%20guide.md#md-setup"' in html
    assert 'href="#md-setup"' in html
    assert 'href="#md-md-setup"' in html
    assert 'href="#md-%E5%AE%89%E8%A3%85"' in html
    assert "%2520" not in html
    assert '<div class="table-wrap" tabindex="0"><table>' in html
    assert "</table>\n</div>" in html


def test_render_markdown_heading_text_and_linear_repeated_headings():
    import time

    md = (
        "Getting\nStarted\n=======\n\n"
        "## ![Install](x.png)\n\n"
        "[Multiline](#getting-started)\n"
        "[Image heading](#install)\n"
    )
    html = render_markdown(md, "handbook", "wiki/index.md")
    assert '<h1 id="md-getting-started">' in html
    assert '<h2 id="md-install">[Install]</h2>' in html
    assert 'href="#md-getting-started"' in html
    assert 'href="#md-install"' in html

    from wiki_hub.web_markdown import _heading_slug

    used: set[str] = set()
    next_suffix: dict[str, int] = {}
    started = time.monotonic()
    ids = [_heading_slug("Repeat", used, next_suffix) for _ in range(25_000)]
    assert time.monotonic() - started < 1.0
    assert ids[0] == "md-repeat"
    assert ids[-1] == "md-repeat-24999"


def test_local_return_preserves_reader_queries():
    assert local_return("/search") == "/"
    assert local_return("/search?q=aisle&wiki=handbook") == "/"
    assert local_return("/wikis/handbook/view?path=wiki/travel.md") == "/wikis/handbook/view?path=wiki%2Ftravel.md"
    assert local_return("/wikis/handbook/view?other=1") == "/wikis/handbook"
    assert local_return("https://evil.example/search?q=x") == "/"


def test_browser_session_revalidation_allows_reader_and_rejects_archived_view(browser_app):
    app, identity = browser_app
    service = app.state.service
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, "owner").status_code == 303
        client.portal.call(service.create, "owner", "handbook", "Team Handbook")
        client.portal.call(service.share, "owner", "handbook", "reader", "read")
        push_files(
            service,
            "handbook",
            {
                "wiki/index.md": "# Team Handbook\n",
                "output/report.pdf": "%PDF-1.4\n",
                "output/summary.txt": "Readable summary.\n",
            },
        )
        # Non-text outputs are listed as plain text rather than broken reader links.
        overview = client.get("/wikis/handbook")
        assert overview.status_code == 200
        assert 'href="/wikis/handbook/view?path=output/summary.txt"' in overview.text
        assert 'href="/wikis/handbook/view?path=output/report.pdf"' not in overview.text
        assert "output/report.pdf" in overview.text
        assert "Open in an authorized local copy" in overview.text

        # Viewer revalidating /wikis/handbook/view succeeds (not falsely treated as admin route).
        assert sign_in(client, app, identity, "reader").status_code == 303
        reval = client.get("/ui/api/session", params={"page": "/wikis/handbook/view"})
        assert reval.status_code == 200
        assert reval.json() == {"active": True}

        # Archiving causes /wikis/handbook/view session check to fail with access_lost even for owner,
        # while /wikis/handbook/settings still passes for owner.
        assert sign_in(client, app, identity, "owner").status_code == 303
        client.portal.call(service.archive, "owner", "handbook", True)
        archived_view = client.get("/ui/api/session", params={"page": "/wikis/handbook/view"})
        assert archived_view.status_code == 403
        assert archived_view.json()["access_lost"] is True
        archived_settings = client.get("/ui/api/session", params={"page": "/wikis/handbook/settings"})
        assert archived_settings.status_code == 200
