"""Tests for GET /api/wikis/{slug}/tree and non-LFS raw/ document downloads."""
import asyncio
import base64
import hashlib
import tracemalloc

import httpx
import pytest
from fastmcp.server.auth import AccessToken, TokenVerifier

from wiki_hub.server import create_app


class _Verifier(TokenVerifier):
    def __init__(self):
        super().__init__(required_scopes=["wiki:access"])

    async def verify_token(self, token):
        if token in ("owner-token", "reader-token"):
            subject = token.removesuffix("-token")
            return AccessToken(
                token=token,
                client_id="test-cli",
                subject=subject,
                scopes=["wiki:access"],
                claims={"sub": subject},
            )
        return None


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_tree_manifest_returns_lfs_and_non_lfs_hashes_without_smudging(settings, service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    app = create_app(settings, service, _Verifier())
    owner = {"Authorization": "Bearer owner-token"}
    reader = {"Authorization": "Bearer reader-token"}

    # 1. Ingest a normal LFS-tracked raw original through the standard pipeline.
    lfs_bytes = b"Quarterly valuation summary 2026-Q3\n"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://wiki.example.test"
    ) as client:
        submitted = await client.post(
            "/api/wikis/starter/submissions",
            headers=owner,
            json={
                "filename": "report.txt",
                "content_base64": base64.b64encode(lfs_bytes).decode(),
                "submission_id": "tree-lfs-1",
                "placement": {"mode": "exact", "folder": "raw/notes"},
            },
        )
        assert submitted.status_code == 202
        await asyncio.gather(*service.tasks)

        # 2. Commit legacy non-LFS raw/ blob, 0-byte blob, symlink, and literal LFS pointer text in wiki/.
        row = service.state.wiki("starter")
        repo = service.git.sync(row)
        legacy_bytes = b"Date,Amount\n2026-09-30,123.45\n"
        literal_pointer = (
            b"version https://git-lfs.github.com/spec/v1\n"
            b"oid sha256:" + b"a" * 64 + b"\n"
            b"size 9999\n"
        )
        work_dir = service.settings.workspace_dir / "legacy-non-lfs-test"
        service.git.run(repo, "worktree", "add", "--detach", str(work_dir), "HEAD")
        try:
            legacy_oid = service.git.run(
                work_dir, "hash-object", "-w", "--no-filters", "--stdin", input_data=legacy_bytes
            ).decode().strip()
            empty_oid = service.git.run(
                work_dir, "hash-object", "-w", "--no-filters", "--stdin", input_data=b""
            ).decode().strip()
            link_oid = service.git.run(
                work_dir, "hash-object", "-w", "--no-filters", "--stdin", input_data=b"../wiki/index.md"
            ).decode().strip()
            pointer_doc_oid = service.git.run(
                work_dir, "hash-object", "-w", "--no-filters", "--stdin", input_data=literal_pointer
            ).decode().strip()
            service.git.run(
                work_dir, "update-index", "--add", "--cacheinfo", f"100644,{legacy_oid},raw/legacy/statement.csv"
            )
            service.git.run(
                work_dir, "update-index", "--add", "--cacheinfo", f"100644,{empty_oid},raw/legacy/empty.txt"
            )
            service.git.run(
                work_dir, "update-index", "--add", "--cacheinfo", f"120000,{link_oid},raw/link"
            )
            service.git.run(
                work_dir, "update-index", "--add", "--cacheinfo", f"100644,{pointer_doc_oid},wiki/lfs-example.md"
            )
            service.git.run(work_dir, "commit", "-m", "Add non-LFS raw, empty, symlink, and wiki pointer example")
            service.git.run(work_dir, "push", "origin", "HEAD:main")
        finally:
            service.git.run(repo, "worktree", "remove", "--force", str(work_dir))

        # 3. Verify /tree never invokes git-lfs smudge.
        def forbid_lfs(*_args, **_kwargs):
            raise AssertionError("tree endpoint must never invoke git-lfs")

        monkeypatch.setattr(service.git, "lfs", forbid_lfs)
        resp = await client.get("/api/wikis/starter/tree", headers=owner)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        body = resp.json()
        assert body["wiki"] == "starter"
        revision = body["revision"]
        assert len(revision) == 40
        paths = [entry["path"] for entry in body["files"]]
        assert paths == sorted(paths)
        by_path = {entry["path"]: entry for entry in body["files"]}

        # Root metadata and symlinks are excluded.
        assert ".gitattributes" not in by_path
        assert "AGENTS.md" not in by_path
        assert "raw/link" not in by_path

        assert by_path["raw/notes/report.txt"] == {
            "path": "raw/notes/report.txt",
            "size": len(lfs_bytes),
            "sha256": hashlib.sha256(lfs_bytes).hexdigest(),
            "lfs": True,
        }
        assert by_path["raw/legacy/statement.csv"] == {
            "path": "raw/legacy/statement.csv",
            "size": len(legacy_bytes),
            "sha256": hashlib.sha256(legacy_bytes).hexdigest(),
            "lfs": False,
        }
        assert by_path["raw/legacy/empty.txt"] == {
            "path": "raw/legacy/empty.txt",
            "size": 0,
            "sha256": hashlib.sha256(b"").hexdigest(),
            "lfs": False,
        }
        # Literal LFS-pointer text in wiki/ is NOT misclassified as lfs=True.
        assert by_path["wiki/lfs-example.md"] == {
            "path": "wiki/lfs-example.md",
            "size": len(literal_pointer),
            "sha256": hashlib.sha256(literal_pointer).hexdigest(),
            "lfs": False,
        }

        # 4. Non-LFS raw/ original downloads cleanly via /document; directories & symlinks are rejected (400).
        doc_resp = await client.get(
            "/api/wikis/starter/document",
            headers=owner,
            params={"path": "raw/legacy/statement.csv", "revision": revision},
        )
        assert doc_resp.status_code == 200
        assert doc_resp.content == legacy_bytes
        assert doc_resp.headers["X-Wiki-Revision"] == revision

        assert (await client.get(
            "/api/wikis/starter/document", headers=owner, params={"path": "raw/legacy", "revision": revision}
        )).status_code == 400
        assert (await client.get(
            "/api/wikis/starter/document", headers=owner, params={"path": "raw/link", "revision": revision}
        )).status_code == 400
        assert (await client.get(
            "/api/wikis/starter/document", headers=owner, params={"path": "raw/legacy/missing.csv"}
        )).status_code == 400

        # 5. Access control: unshared, shared, suspended, revoked, archived, and trashed.
        assert (await client.get("/api/wikis/starter/tree", headers=reader)).status_code == 403
        await service.share("owner", "starter", "reader", "read")
        assert (await client.get("/api/wikis/starter/tree", headers=reader)).status_code == 200

        await service.user_status("owner", "reader", suspended=True)
        assert (await client.get("/api/wikis/starter/tree", headers=reader)).status_code == 403
        await service.user_status("owner", "reader", suspended=False)
        assert (await client.get("/api/wikis/starter/tree", headers=reader)).status_code == 200

        await service.share("owner", "starter", "reader", "none")
        assert (await client.get("/api/wikis/starter/tree", headers=reader)).status_code == 403

        await service.archive("owner", "starter", True)
        assert (await client.get("/api/wikis/starter/tree", headers=owner)).status_code == 403
        assert (await client.get(
            "/api/wikis/starter/document",
            headers=owner,
            params={"path": "raw/legacy/statement.csv", "revision": revision},
        )).status_code == 403
        await service.archive("owner", "starter", False)

        assert (await client.post("/api/wikis/starter/trash", headers=owner)).status_code == 200
        assert (await client.get("/api/wikis/starter/tree", headers=owner)).status_code == 403


async def test_document_rejects_malformed_lfs_pointer_and_streams_large_non_lfs_blob(settings, service):
    await service.create("owner", "starter", "Starter")
    app = create_app(settings, service, _Verifier())
    owner = {"Authorization": "Bearer owner-token"}

    row = service.state.wiki("starter")
    repo = service.git.sync(row)
    large_blob = (b"0123456789abcdef" * 64) * 4096  # 4 MiB non-LFS blob
    expected_digest = hashlib.sha256(large_blob).hexdigest()
    work_dir = service.settings.workspace_dir / "malformed-and-large-test"
    service.git.run(repo, "worktree", "add", "--detach", str(work_dir), "HEAD")
    try:
        bad_oid = service.git.run(
            work_dir,
            "hash-object", "-w", "--no-filters", "--stdin",
            input_data=b"version https://git-lfs.github.com/spec/v1\noid sha256:not-a-valid-hex\n",
        ).decode().strip()
        large_oid = service.git.run(
            work_dir, "hash-object", "-w", "--no-filters", "--stdin", input_data=large_blob
        ).decode().strip()
        service.git.run(
            work_dir, "update-index", "--add", "--cacheinfo", f"100644,{bad_oid},raw/broken/bad.pdf"
        )
        service.git.run(
            work_dir, "update-index", "--add", "--cacheinfo", f"100644,{large_oid},raw/legacy/large.bin"
        )
        service.git.run(work_dir, "commit", "-m", "Add malformed LFS pointer and large non-LFS blob")
        service.git.run(work_dir, "push", "origin", "HEAD:main")
    finally:
        service.git.run(repo, "worktree", "remove", "--force", str(work_dir))

    # Bounded Python memory when streaming a 4 MiB non-LFS blob to disk.
    tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        downloaded = service.git.original(row, "raw/legacy/large.bin")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak - before < 1_000_000
    assert hashlib.sha256(downloaded.read_bytes()).hexdigest() == expected_digest

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://wiki.example.test"
    ) as client:
        resp = await client.get(
            "/api/wikis/starter/document",
            headers=owner,
            params={"path": "raw/broken/bad.pdf"},
        )
        assert resp.status_code == 400
        assert "Git LFS" in resp.json()["error"]
