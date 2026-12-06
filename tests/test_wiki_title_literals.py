"""Wiki titles remain literal text when their optional index heading is renamed."""

import pytest
from markdown_it import MarkdownIt


@pytest.mark.parametrize("title", ["Road *map*", "C++", "Manual [draft]", r"Path\name", "Plan #",
                                   "A &copy; B", "A &#35; B"])
async def test_rename_updates_seeded_literal_heading(service, title):
    await service.create("owner", "starter", title)
    before = (await service.read_page("owner", "starter", "wiki/index.md"))["content"]
    heading = MarkdownIt().parse(before)[1]
    assert "".join(child.content for child in heading.children) == title
    result = await service.rename("owner", "starter", "Field guide", title)
    assert result["index_updated"] is True
    after = (await service.read_page("owner", "starter", "wiki/index.md"))["content"]
    assert after.splitlines()[0] == "# Field guide"
    assert after.partition("\n")[2] == before.partition("\n")[2]
    assert service.state.wiki("starter")["title"] == "Field guide"


@pytest.mark.parametrize("title", ["Road *map*", "[Guide](https://example.com/)",
                                   "![Guide](https://example.com/image.png)", "<b>Guide</b>",
                                   r"Path\name", "Plan #", "A &copy; B", "A &#35; B"])
async def test_rename_heading_renders_title_as_text_then_renames_again(service, title):
    await service.create("owner", "starter", "Starter")
    before = (await service.read_page("owner", "starter", "wiki/index.md"))["content"]
    result = await service.rename("owner", "starter", title, "Starter")
    assert result["index_updated"] is True
    page = (await service.read_page("owner", "starter", "wiki/index.md"))["content"]
    tokens = MarkdownIt().parse(page)
    assert tokens[0].type == "heading_open"
    children = tokens[1].children
    assert all(child.type == "text" for child in children)
    assert "".join(child.content for child in children) == title
    assert page.partition("\n")[2] == before.partition("\n")[2]
    result = await service.rename("owner", "starter", "Final guide", title)
    assert result["index_updated"] is True
    assert (await service.read_page("owner", "starter", "wiki/index.md"))["content"].startswith("# Final guide\n")


@pytest.mark.parametrize("title,encoded", [
    ("R&D *plan*", r"R&D \*plan\*"),
    ("A &copy; [draft]", r"A &copy; \[draft\]"),
    ("A &#35; B", r"A &\#35; B"),
    ("A & B\\", "A & B\\\\"),
    ("A & B++", r"A & B\+\+"),
    ("C++", r"C\+\+"),
    ("A & B", "A & B"),
])
async def test_legacy_seed_encoding_still_matches_heading(service, monkeypatch, title, encoded):
    from wiki_hub import gitstore

    original = gitstore.initial_files

    def old_seed(name, purpose=""):
        files = original(name, purpose)
        files["wiki/index.md"] = "# " + encoded + "\n" + files["wiki/index.md"].partition("\n")[2]
        return files

    with monkeypatch.context() as patch:
        patch.setattr(gitstore, "initial_files", old_seed)
        await service.create("owner", "starter", title)
    before = (await service.read_page("owner", "starter", "wiki/index.md"))["content"]
    assert before.splitlines()[0] == "# " + encoded
    result = await service.rename("owner", "starter", "Final guide", title)
    assert result["index_updated"] is True
    page = (await service.read_page("owner", "starter", "wiki/index.md"))["content"]
    assert page == "# Final guide\n" + before.partition("\n")[2]


def publish_index(service, content):
    repo = service.git.sync(service.state.wiki("starter"))
    (repo / "wiki/index.md").write_bytes(content.encode())
    service.git.run(repo, "add", "wiki/index.md")
    service.git.run(repo, "commit", "-m", "Synthetic heading shape")
    service.git.run(repo, "push", "origin", "HEAD:main")
    return service.git.revision(repo)


@pytest.mark.parametrize("heading", ["  # A \\*plan\\*\n", "  A \\*plan\\*\n  ===\n"])
async def test_nested_first_h1_is_not_renamed_or_skipped(service, heading):
    await service.create("owner", "starter", "A *plan*")
    before = "- Intro\n\n" + heading + "\n  Nested body\n\n# A \\*plan\\*\n"
    revision = publish_index(service, before)
    assert next(t for t in MarkdownIt().parse(before) if t.type == "heading_open").level > 0
    result = await service.rename("owner", "starter", "Final guide", "A *plan*")
    assert result["index_updated"] is False and result["revision"] is None
    repo = service.git.sync(service.state.wiki("starter"))
    assert service.git.revision(repo) == revision
    assert service.git.run(repo, "show", "HEAD:wiki/index.md").decode() == before


@pytest.mark.parametrize("indent", [0, 1, 2, 3])
async def test_root_setext_heading_preserves_indentation_and_body(service, indent):
    await service.create("owner", "starter", "Starter")
    before = " " * indent + "Starter\n===\n\nBody stays unchanged.\n"
    publish_index(service, before)
    result = await service.rename("owner", "starter", "New *title*", "Starter")
    assert result["index_updated"] is True
    page = (await service.read_page("owner", "starter", "wiki/index.md"))["content"]
    assert page == " " * indent + "New \\*title\\*\n===\n\nBody stays unchanged.\n"
    assert MarkdownIt().parse(page)[0].level == 0
