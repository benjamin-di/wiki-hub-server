"""Contract tests for the feature-flagged Spaces + WebDAV Phase 0 spike."""

import asyncio
import xml.etree.ElementTree as ET
from dataclasses import replace

import httpx
from fastmcp.server.auth import AccessToken, TokenVerifier

from wiki_hub.dav import (
    DAV_PREFIX,
    PERM_ADD_ONLY,
    PERM_DELETE_ONLY,
    PERM_READ_WRITE,
    PERM_READONLY,
)
from wiki_hub.server import create_app

NS = {"d": "DAV:", "oc": "http://owncloud.org/ns"}


class DavFixtureVerifier(TokenVerifier):
    def __init__(self):
        super().__init__(required_scopes=["wiki:access"])

    async def verify_token(self, token):
        if token in ("owner-token", "writer-token", "contrib-token", "reader-token", "stranger-token"):
            subject = token.removesuffix("-token")
            return AccessToken(
                token=token,
                client_id="desktop-spike",
                subject=subject,
                scopes=["wiki:access"],
                claims={"sub": subject},
            )
        return None


def _dav_settings(settings, **overrides):
    params = {"dav_enabled": True, "dav_oidc_client_id": "OpenCloudDesktop", **overrides}
    return replace(settings, **params)


def _parse_propfind(xml_bytes: bytes) -> dict[str, dict[str, str]]:
    root = ET.fromstring(xml_bytes)
    result = {}
    for resp in root.findall("d:response", NS):
        href = resp.findtext("d:href", default="", namespaces=NS)
        prop = resp.find("d:propstat/d:prop", NS)
        assert prop is not None
        is_dir = prop.find("d:resourcetype/d:collection", NS) is not None
        result[href] = {
            "is_dir": "true" if is_dir else "false",
            "etag": (prop.findtext("d:getetag", default="", namespaces=NS)).strip('"'),
            "id": prop.findtext("oc:id", default="", namespaces=NS),
            "permissions": prop.findtext("oc:permissions", default="", namespaces=NS),
            "size": prop.findtext("d:getcontentlength", default="", namespaces=NS),
            "checksum": prop.findtext("oc:checksums/oc:checksum", default="", namespaces=NS),
        }
    return result


async def test_dav_disabled_by_default_exposes_no_routes_or_state(settings, service):
    app = create_app(settings, service, DavFixtureVerifier())
    assert not (settings.state_dir / "dav-spike.db").exists()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        for path in ("/status.php", "/.well-known/webfinger", "/graph/v1.0/me/drives", DAV_PREFIX):
            resp = await client.get(path, headers={"Authorization": "Bearer owner-token"})
            assert resp.status_code == 404


async def test_webfinger_status_capabilities_and_single_space(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        opts = await client.request("OPTIONS", DAV_PREFIX)
        assert opts.status_code == 200
        assert opts.headers["dav"] == "1"

        wf = await client.get(
            "/.well-known/webfinger",
            params={"resource": dav_settings.public_url, "rel": "http://openid.net/specs/connect/1.0/issuer"},
        )
        assert wf.status_code == 200
        assert "application/json" in wf.headers["content-type"]
        wf_body = wf.json()
        assert wf_body["subject"] == dav_settings.public_url
        assert wf_body["links"][0]["href"] == dav_settings.oidc_issuer
        assert wf_body["properties"]["http://opencloud.eu/ns/oidc/client_id"] == "OpenCloudDesktop"
        assert wf_body["properties"]["http://opencloud.eu/ns/oidc/scopes"] == ["openid", "offline_access"]

        acct_resource = f"acct:me@{dav_settings.public_url.split('://', 1)[1].split('/', 1)[0]}"
        assert (
            await client.get("/.well-known/webfinger", params={"resource": acct_resource})
        ).status_code == 401
        agent = await service.add_agent("owner", "webfinger-bot")
        assert (
            await client.get(
                "/.well-known/webfinger",
                params={"resource": acct_resource},
                headers={"Authorization": f"Bearer {agent['credential']}"},
            )
        ).status_code == 403
        assert (
            await client.get(
                "/.well-known/webfinger",
                params={"resource": "acct:me@other.example"},
                headers=owner,
            )
        ).status_code == 404
        wf_inst = await client.get(
            "/.well-known/webfinger",
            params={"resource": acct_resource},
            headers=owner,
        )
        assert wf_inst.status_code == 200
        assert "application/json" in wf_inst.headers["content-type"]
        wf_inst_body = wf_inst.json()
        assert wf_inst_body["subject"] == acct_resource
        instance_links = [
            link for link in wf_inst_body["links"]
            if link["rel"] == "http://webfinger.opencloud/rel/server-instance"
        ]
        assert len(instance_links) == 1
        assert instance_links[0]["href"] == dav_settings.public_url.rstrip("/")
        wf_inst_rel = await client.get(
            "/.well-known/webfinger",
            params={
                "resource": acct_resource,
                "rel": "http://webfinger.opencloud/rel/server-instance",
            },
            headers=owner,
        )
        assert wf_inst_rel.status_code == 200
        assert wf_inst_rel.json()["links"] == instance_links
        assert (
            await client.get(
                "/.well-known/webfinger",
                params={"resource": acct_resource, "rel": "http://example.invalid/rel/other"},
                headers=owner,
            )
        ).status_code == 404

        status = await client.get("/status.php")
        assert status.status_code == 200
        assert status.json()["installed"] is True

        assert (await client.get("/ocs/v2.php/cloud/capabilities")).status_code == 401
        caps_v1 = await client.get("/ocs/v1.php/cloud/capabilities", headers=owner)
        assert caps_v1.json()["ocs"]["meta"]["statuscode"] == 100
        caps = await client.get("/ocs/v2.php/cloud/capabilities", headers=owner)
        assert caps.status_code == 200
        assert caps.json()["ocs"]["meta"]["statuscode"] == 200
        caps_data = caps.json()["ocs"]["data"]["capabilities"]
        assert caps_data["core"]["pollinterval"] == 30000
        assert caps_data["spaces"]["enabled"] is True
        assert caps_data["files"]["bigfilechunking"] is False
        assert caps_data["files_sharing"]["api_enabled"] is False

        user = await client.get("/ocs/v2.php/cloud/user", headers=owner)
        assert user.status_code == 200
        assert user.json()["ocs"]["data"]["id"] == "owner"

        me = await client.get("/graph/v1.0/me", headers=owner)
        assert me.status_code == 200
        assert me.json()["id"] == "owner"

        drives = await client.get("/graph/v1.0/me/drives", headers=owner)
        assert drives.status_code == 200
        values = drives.json()["value"]
        assert len(values) == 1
        assert values[0]["id"] == "wikis"
        assert values[0]["name"] == "Wikis"
        assert values[0]["root"]["webDavUrl"] == f"{dav_settings.public_url}{DAV_PREFIX}"


async def test_propfind_zones_permissions_and_role_isolation(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "contrib", "contribute")
    await service.share("owner", "starter", "reader", "read")
    app = create_app(dav_settings, service, DavFixtureVerifier())

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        owner = {"Authorization": "Bearer owner-token"}
        contrib = {"Authorization": "Bearer contrib-token"}
        reader = {"Authorization": "Bearer reader-token"}
        stranger = {"Authorization": "Bearer stranger-token"}

        # Root listing shows only authorized wikis.
        root_owner = await client.request("PROPFIND", DAV_PREFIX, headers={**owner, "Depth": "1"})
        assert root_owner.status_code == 207
        assert "application/xml; charset=utf-8" in root_owner.headers["content-type"]
        entries = _parse_propfind(root_owner.content)
        assert f"{DAV_PREFIX}/" in entries
        assert f"{DAV_PREFIX}/starter/" in entries
        assert entries[f"{DAV_PREFIX}/"]["permissions"] == PERM_READONLY

        root_stranger = await client.request("PROPFIND", DAV_PREFIX, headers={**stranger, "Depth": "1"})
        assert f"{DAV_PREFIX}/starter/" not in _parse_propfind(root_stranger.content)

        # Wiki folder shows 4 zones with role-specific oc:permissions (top-level wiki/output are add-only CK).
        wiki_owner = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter", headers={**owner, "Depth": "1"})).content
        )
        assert wiki_owner[f"{DAV_PREFIX}/starter/wiki/"]["permissions"] == PERM_ADD_ONLY
        assert wiki_owner[f"{DAV_PREFIX}/starter/output/"]["permissions"] == PERM_ADD_ONLY
        assert wiki_owner[f"{DAV_PREFIX}/starter/raw/"]["permissions"] == PERM_ADD_ONLY
        assert wiki_owner[f"{DAV_PREFIX}/starter/reference/"]["permissions"] == PERM_READONLY

        # Files inside wiki/ have full WDNVCK for writers.
        wiki_dir = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki", headers={**owner, "Depth": "1"})).content
        )
        assert wiki_dir[f"{DAV_PREFIX}/starter/wiki/index.md"]["permissions"] == PERM_READ_WRITE

        wiki_contrib = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter", headers={**contrib, "Depth": "1"})).content
        )
        assert wiki_contrib[f"{DAV_PREFIX}/starter/wiki/"]["permissions"] == PERM_READONLY
        assert wiki_contrib[f"{DAV_PREFIX}/starter/output/"]["permissions"] == PERM_READONLY
        assert wiki_contrib[f"{DAV_PREFIX}/starter/raw/"]["permissions"] == PERM_ADD_ONLY
        assert wiki_contrib[f"{DAV_PREFIX}/starter/reference/"]["permissions"] == PERM_READONLY

        wiki_reader = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter", headers={**reader, "Depth": "1"})).content
        )
        for zone in ("wiki", "output", "raw", "reference"):
            assert wiki_reader[f"{DAV_PREFIX}/starter/{zone}/"]["permissions"] == PERM_READONLY

        # Agents are rejected even with a valid agent token.
        agent = await service.add_agent("owner", "local-bot")
        agent_hdr = {"Authorization": f"Bearer {agent['credential']}"}
        assert (await client.request("PROPFIND", DAV_PREFIX, headers=agent_hdr)).status_code == 403


async def test_put_conflict_412_range_get_mkcol_move_and_delete(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "reader", "read")
    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}
    reader = {"Authorization": "Bearer reader-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        # Read-only users cannot PUT.
        denied = await client.put(f"{DAV_PREFIX}/starter/wiki/nope.md", headers=reader, content=b"# Nope\n")
        assert denied.status_code == 403

        # Ignored Office temp file and ignored parent folder are refused.
        for bad_path in ("output/~$report.docx", "wiki/~$tmp/note.md"):
            resp = await client.put(f"{DAV_PREFIX}/starter/{bad_path}", headers=owner, content=b"x")
            assert resp.status_code == 403

        # MKCOL sibling directories survive a PUT into another folder.
        assert (await client.request("MKCOL", f"{DAV_PREFIX}/starter/wiki/notes", headers=owner)).status_code == 201
        assert (await client.request("MKCOL", f"{DAV_PREFIX}/starter/wiki/empty_dir", headers=owner)).status_code == 201
        created = await client.put(
            f"{DAV_PREFIX}/starter/wiki/notes/plan.md",
            headers={**owner, "If-None-Match": "*"},
            content=b"# Plan\n\nInitial draft.\n",
        )
        assert created.status_code == 201
        etag1 = created.headers["etag"].strip('"')
        assert etag1
        assert created.headers["oc-fileid"]

        wiki_listing = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki", headers={**owner, "Depth": "1"})).content
        )
        assert f"{DAV_PREFIX}/starter/wiki/empty_dir/" in wiki_listing

        # Case-insensitive collision is rejected with 409.
        collision = await client.put(
            f"{DAV_PREFIX}/starter/wiki/notes/PLAN.MD",
            headers=owner,
            content=b"# Duplicate\n",
        )
        assert collision.status_code == 409

        # GET full and Range.
        full = await client.get(f"{DAV_PREFIX}/starter/wiki/notes/plan.md", headers=owner)
        assert full.status_code == 200
        assert full.content == b"# Plan\n\nInitial draft.\n"
        assert full.headers["etag"].strip('"') == etag1

        partial = await client.get(
            f"{DAV_PREFIX}/starter/wiki/notes/plan.md",
            headers={**owner, "Range": "bytes=0-5"},
        )
        assert partial.status_code == 206
        assert partial.content == b"# Plan"
        assert partial.headers["content-range"] == f"bytes 0-5/{len(full.content)}"

        # Conditional update succeeds with matching ETag.
        updated = await client.put(
            f"{DAV_PREFIX}/starter/wiki/notes/plan.md",
            headers={**owner, "If-Match": f'"{etag1}"'},
            content=b"# Plan\n\nSecond version.\n",
        )
        assert updated.status_code == 204
        etag2 = updated.headers["etag"].strip('"')
        assert etag2 != etag1

        # Stale If-Match triggers 412 Precondition Failed without overwriting server bytes.
        stale = await client.put(
            f"{DAV_PREFIX}/starter/wiki/notes/plan.md",
            headers={**owner, "If-Match": f'"{etag1}"'},
            content=b"# Plan\n\nStale offline edit.\n",
        )
        assert stale.status_code == 412
        current = await client.get(f"{DAV_PREFIX}/starter/wiki/notes/plan.md", headers=owner)
        assert current.content == b"# Plan\n\nSecond version.\n"

        # Self-move and ancestor/descendant moves are rejected cleanly without data loss.
        self_move = await client.request(
            "MOVE",
            f"{DAV_PREFIX}/starter/wiki/notes/plan.md",
            headers={**owner, "Destination": f"{DAV_PREFIX}/starter/wiki/notes/plan.md"},
        )
        assert self_move.status_code == 403
        sub_move = await client.request(
            "MOVE",
            f"{DAV_PREFIX}/starter/wiki/notes",
            headers={**owner, "Destination": f"{DAV_PREFIX}/starter/wiki/notes/nested"},
        )
        assert sub_move.status_code == 409
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/notes/plan.md", headers=owner)).status_code == 200

        # MOVE with stale If-Match returns 412; valid MOVE returns 201.
        stale_move = await client.request(
            "MOVE",
            f"{DAV_PREFIX}/starter/wiki/notes/plan.md",
            headers={**owner, "If-Match": f'"{etag1}"', "Destination": f"{DAV_PREFIX}/starter/wiki/notes/final.md"},
        )
        assert stale_move.status_code == 412
        moved = await client.request(
            "MOVE",
            f"{DAV_PREFIX}/starter/wiki/notes/plan.md",
            headers={**owner, "If-Match": f'"{etag2}"', "Destination": f"{DAV_PREFIX}/starter/wiki/notes/final.md"},
        )
        assert moved.status_code == 201
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/notes/plan.md", headers=owner)).status_code == 404
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/notes/final.md", headers=owner)).content == (
            b"# Plan\n\nSecond version.\n"
        )

        # DELETE removes file in wiki/.
        deleted = await client.delete(f"{DAV_PREFIX}/starter/wiki/notes/final.md", headers=owner)
        assert deleted.status_code == 204
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/notes/final.md", headers=owner)).status_code == 404

        # Ancestor case collisions are rejected on PUT and MOVE.
        r1 = await client.put(f"{DAV_PREFIX}/starter/wiki/Notes/first.md", headers=owner, content=b"a")
        assert r1.status_code == 201
        r2 = await client.put(f"{DAV_PREFIX}/starter/wiki/notes/second.md", headers=owner, content=b"b")
        assert r2.status_code == 409
        r3 = await client.put(f"{DAV_PREFIX}/starter/wiki/other.md", headers=owner, content=b"c")
        assert r3.status_code == 201
        assert (await client.request(
            "MOVE", f"{DAV_PREFIX}/starter/wiki/other.md",
            headers={**owner, "Destination": f"{DAV_PREFIX}/starter/wiki/notes/other.md"},
        )).status_code == 409

        # Stale directory ETag is rejected on MOVE and DELETE with 412; current ETag succeeds.
        p1 = await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki/Notes", headers={**owner, "Depth": "0"})
        dir_etag1 = _parse_propfind(p1.content)[f"{DAV_PREFIX}/starter/wiki/Notes/"]["etag"]
        r4 = await client.put(f"{DAV_PREFIX}/starter/wiki/Notes/second.md", headers=owner, content=b"d")
        assert r4.status_code == 201
        assert (await client.request(
            "MOVE", f"{DAV_PREFIX}/starter/wiki/Notes",
            headers={**owner, "If-Match": f'"{dir_etag1}"', "Destination": f"{DAV_PREFIX}/starter/wiki/Moved"},
        )).status_code == 412
        assert (await client.delete(
            f"{DAV_PREFIX}/starter/wiki/Notes",
            headers={**owner, "If-Match": f'"{dir_etag1}"'},
        )).status_code == 412
        p2 = await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki/Notes", headers={**owner, "Depth": "0"})
        dir_etag2 = _parse_propfind(p2.content)[f"{DAV_PREFIX}/starter/wiki/Notes/"]["etag"]
        assert dir_etag2 != dir_etag1
        # Weak If-Match validators are rejected with 412 per RFC 9110 strong comparison.
        assert (await client.delete(
            f"{DAV_PREFIX}/starter/wiki/Notes",
            headers={**owner, "If-Match": f'W/"{dir_etag2}"'},
        )).status_code == 412
        # Virtual-only directory MOVE and tracked parent MOVE preserving virtual child.
        assert (await client.request("MKCOL", f"{DAV_PREFIX}/starter/wiki/vsrc", headers=owner)).status_code == 201
        vmove = await client.request(
            "MOVE", f"{DAV_PREFIX}/starter/wiki/vsrc",
            headers={**owner, "Destination": f"{DAV_PREFIX}/starter/wiki/vdst"},
        )
        assert vmove.status_code == 201
        vresp = await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki/vdst", headers={**owner, "Depth": "0"})
        vprop = _parse_propfind(vresp.content)
        assert vprop[f"{DAV_PREFIX}/starter/wiki/vdst/"]["etag"] == vmove.headers["etag"].strip('"')
        mksub = await client.request("MKCOL", f"{DAV_PREFIX}/starter/wiki/Notes/empty-sub", headers=owner)
        assert mksub.status_code == 201
        nresp = await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki/Notes", headers={**owner, "Depth": "0"})
        nprop = _parse_propfind(nresp.content)
        notes_etag = nprop[f"{DAV_PREFIX}/starter/wiki/Notes/"]["etag"]
        pmove = await client.request(
            "MOVE", f"{DAV_PREFIX}/starter/wiki/Notes",
            headers={**owner, "If-Match": f'"{notes_etag}"', "Destination": f"{DAV_PREFIX}/starter/wiki/NotesMoved"},
        )
        assert pmove.status_code == 201
        pmprop = _parse_propfind(
            (await client.request(
                "PROPFIND", f"{DAV_PREFIX}/starter/wiki/NotesMoved", headers={**owner, "Depth": "1"}
            )).content
        )
        assert f"{DAV_PREFIX}/starter/wiki/NotesMoved/empty-sub/" in pmprop
        assert pmprop[f"{DAV_PREFIX}/starter/wiki/NotesMoved/"]["etag"] == pmove.headers["etag"].strip('"')
        assert (await client.delete(
            f"{DAV_PREFIX}/starter/wiki/NotesMoved",
            headers={**owner, "If-Match": pmove.headers["etag"]},
        )).status_code == 204

        # Virtual-over-tracked MOVE that removes a parent's last tracked file preserves the parent as virtual,
        # and an 8-hex empty virtual child directory does not block parent MOVE.
        assert (await client.put(
            f"{DAV_PREFIX}/starter/wiki/par/only.md", headers=owner, content=b"last\n"
        )).status_code == 201
        assert (await client.request(
            "MKCOL", f"{DAV_PREFIX}/starter/wiki/deadbeef", headers=owner
        )).status_code == 201
        over = await client.request(
            "MOVE", f"{DAV_PREFIX}/starter/wiki/deadbeef",
            headers={**owner, "Destination": f"{DAV_PREFIX}/starter/wiki/par/only.md"},
        )
        assert over.status_code == 204
        par_listing = _parse_propfind(
            (await client.request(
                "PROPFIND", f"{DAV_PREFIX}/starter/wiki/par", headers={**owner, "Depth": "1"}
            )).content
        )
        assert f"{DAV_PREFIX}/starter/wiki/par/only.md/" in par_listing


async def test_gitignore_enforced_on_put_and_directory_move_prevents_silent_deletion(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    # Commit a .gitignore rule under wiki/ and a tracked directory.
    wiki_row = service.state.wiki("starter")
    repo, work, base = service.git.worktree(wiki_row, "setup-ignore")
    try:
        (work / "wiki/.gitignore").write_text("ignored/**\n*.secret\n", encoding="utf-8")
        (work / "wiki/keep").mkdir(parents=True, exist_ok=True)
        (work / "wiki/keep/a.md").write_text("# Keep\n", encoding="utf-8")
        service.git.run(work, "add", "wiki/.gitignore", "wiki/keep/a.md")
        service.git.run(work, "commit", "-m", "Add ignore rule and tracked file")
        service.git._push_commit(wiki_row, repo, work, base, validate_content=False)
    finally:
        service.git.cleanup(repo, work)

    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        # PUT matching .gitignore is rejected with 403 (not 502).
        put_ignored = await client.put(f"{DAV_PREFIX}/starter/wiki/note.secret", headers=owner, content=b"x")
        assert put_ignored.status_code == 403

        # Directory MOVE into .gitignore-matched path is rejected with 403 and preserves tracked source file!
        move_ignored = await client.request(
            "MOVE",
            f"{DAV_PREFIX}/starter/wiki/keep",
            headers={**owner, "Destination": f"{DAV_PREFIX}/starter/wiki/ignored"},
        )
        assert move_ignored.status_code == 403
        preserved = await client.get(f"{DAV_PREFIX}/starter/wiki/keep/a.md", headers=owner)
        assert preserved.status_code == 200
        assert preserved.content == b"# Keep\n"


async def test_raw_drop_pending_projection_ingest_transition_and_immutability(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "contrib", "contribute")
    app = create_app(dav_settings, service, DavFixtureVerifier())
    contrib = {"Authorization": "Bearer contrib-token"}
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        # Drop a new source into raw/ as contributor.
        payload = b"Workshop schedule: opens at 09:30.\n"
        drop = await client.put(
            f"{DAV_PREFIX}/starter/raw/schedule.txt",
            headers=contrib,
            content=payload,
        )
        assert drop.status_code == 201
        job_id = drop.headers["x-wiki-job-id"]
        drop_etag = drop.headers["etag"].strip('"')
        assert drop_etag
        assert drop.headers["oc-fileid"]

        # Wait for the background ingest job to finish.
        for _ in range(100):
            job = await service.job("owner", job_id)
            if job["status"] not in ("queued", "running", "publishing"):
                break
            await asyncio.sleep(0.05)
        assert job["status"] == "completed"
        filed_path = job["filed_path"]
        assert filed_path and filed_path.startswith("raw/")

        # After completion, pending drop retires and filed original + updated wiki page appear.
        raw_tree = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/raw", headers={**owner, "Depth": "1"})).content
        )
        assert f"{DAV_PREFIX}/starter/raw/schedule.txt" not in raw_tree

        filed_resp = await client.request(
            "PROPFIND", f"{DAV_PREFIX}/starter/{filed_path}", headers={**owner, "Depth": "0"}
        )
        filed_prop = _parse_propfind(filed_resp.content)
        entry = filed_prop[f"{DAV_PREFIX}/starter/{filed_path}"]
        assert entry["permissions"] == PERM_READONLY
        assert entry["size"] == str(len(payload))
        assert entry["etag"] == drop_etag

        # Accepted original can be downloaded byte-for-byte, but cannot be overwritten or deleted.
        downloaded = await client.get(f"{DAV_PREFIX}/starter/{filed_path}", headers=owner)
        assert downloaded.status_code == 200
        assert downloaded.content == payload

        assert (
            await client.put(f"{DAV_PREFIX}/starter/{filed_path}", headers=owner, content=b"tampered")
        ).status_code == 403
        assert (await client.delete(f"{DAV_PREFIX}/starter/{filed_path}", headers=owner)).status_code == 403

        # Generated wiki page is visible in PROPFIND and readable.
        page = await client.get(f"{DAV_PREFIX}/starter/wiki/workshop.md", headers=owner)
        assert page.status_code == 200
        assert b"09:30" in page.content


async def test_failed_raw_drop_stays_visible_and_deletable(settings, service, monkeypatch):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")

    async def boom(*_args, **_kwargs):
        raise RuntimeError("synthetic worker failure")

    monkeypatch.setattr(service, "runner", boom)
    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        drop = await client.put(f"{DAV_PREFIX}/starter/raw/bad.txt", headers=owner, content=b"source text\n")
        assert drop.status_code == 201
        job_id = drop.headers["x-wiki-job-id"]

        for _ in range(100):
            job = await service.job("owner", job_id)
            if job["status"] not in ("queued", "running", "publishing"):
                break
            await asyncio.sleep(0.05)
        assert job["status"] == "failed"

        listing = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/raw", headers={**owner, "Depth": "1"})).content
        )
        failed_entry = listing[f"{DAV_PREFIX}/starter/raw/bad.txt"]
        assert failed_entry["permissions"] == PERM_DELETE_ONLY
        assert (await client.get(f"{DAV_PREFIX}/starter/raw/bad.txt", headers=owner)).content == b"source text\n"
        assert (await client.delete(f"{DAV_PREFIX}/starter/raw/bad.txt", headers=owner)).status_code == 204
        listing_after = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/raw", headers={**owner, "Depth": "1"})).content
        )
        assert f"{DAV_PREFIX}/starter/raw/bad.txt" not in listing_after

        # Re-uploading the same path and bytes after explicit deletion starts a fresh job ID.
        retry_drop = await client.put(f"{DAV_PREFIX}/starter/raw/bad.txt", headers=owner, content=b"source text\n")
        assert retry_drop.status_code == 201
        assert retry_drop.headers["x-wiki-job-id"] != job_id

        # purge_dav_wiki cleans flat wiki-prefixed spools (rollback-compatible with 6.3.3) and orphaned writes.
        from wiki_hub.dav import purge_dav_wiki
        drops_dir = dav_settings.state_dir / "dav-drops"
        orphan = drops_dir / f"starter.{'a' * 32}.bin"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"interrupted upload bytes")
        assert list(drops_dir.glob("*.bin"))
        purge_dav_wiki(dav_settings.state_dir, "starter")
        assert not list(drops_dir.rglob("*.bin"))
        assert not orphan.exists()


async def test_revocation_unshare_archive_and_local_copy_policy(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "reader", "read")
    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}
    reader = {"Authorization": "Bearer reader-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/index.md", headers=reader)).status_code == 200

        # Unsharing removes access immediately.
        await service.share("owner", "starter", "reader", "none")
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/index.md", headers=reader)).status_code == 404

        # Disabling local_copies hides the wiki from desktop sync.
        await service.wiki_settings("owner", "starter", False)
        root_disabled = _parse_propfind(
            (await client.request("PROPFIND", DAV_PREFIX, headers={**owner, "Depth": "1"})).content
        )
        assert f"{DAV_PREFIX}/starter/" not in root_disabled
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/index.md", headers=owner)).status_code == 404

        # Re-enable copies, then archive: archived wiki is sealed and hidden.
        await service.wiki_settings("owner", "starter", True)
        await service.archive("owner", "starter", True)
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/index.md", headers=owner)).status_code == 404

        # Suspending a user rejects all DAV requests immediately with 403.
        await service.user_status("owner", "reader", True)
        assert (await client.request("PROPFIND", DAV_PREFIX, headers=reader)).status_code == 403


async def test_inflight_raw_drop_is_stable_readonly_and_supports_exact_folder(settings, service, monkeypatch):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    started, release = asyncio.Event(), asyncio.Event()
    original_runner = service.runner

    async def gated_runner(work, job, raw, reference):
        started.set()
        await asyncio.wait_for(release.wait(), 10)
        return await original_runner(work, job, raw, reference)

    monkeypatch.setattr(service, "runner", gated_runner)
    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        assert (await client.request("MKCOL", f"{DAV_PREFIX}/starter/raw/notes", headers=owner)).status_code == 201
        payload = b"Exact-folder drop text.\n"
        drop = await client.put(f"{DAV_PREFIX}/starter/raw/notes/entry.txt", headers=owner, content=payload)
        assert drop.status_code == 201
        job_id = drop.headers["x-wiki-job-id"]
        etag = drop.headers["etag"].strip('"')
        file_id = drop.headers["oc-fileid"]

        await asyncio.wait_for(started.wait(), 10)
        try:
            # While running, PROPFIND shows the drop with stable ETag/fileid and read-only permission.
            notes_resp = await client.request(
                "PROPFIND", f"{DAV_PREFIX}/starter/raw/notes", headers={**owner, "Depth": "1"}
            )
            listing = _parse_propfind(notes_resp.content)
            in_flight = listing[f"{DAV_PREFIX}/starter/raw/notes/entry.txt"]
            assert in_flight["etag"] == etag
            assert in_flight["id"] == file_id
            assert in_flight["permissions"] == PERM_READONLY
            assert (await client.delete(f"{DAV_PREFIX}/starter/raw/notes/entry.txt", headers=owner)).status_code == 403

            # Identical retry is idempotent.
            retry = await client.put(f"{DAV_PREFIX}/starter/raw/notes/entry.txt", headers=owner, content=payload)
            assert retry.status_code == 201
            assert retry.headers["oc-fileid"] == file_id
        finally:
            release.set()

        for _ in range(100):
            job = await service.job("owner", job_id)
            if job["status"] not in ("queued", "running", "publishing"):
                break
            await asyncio.sleep(0.05)
        assert job["status"] == "completed"
        assert job["filed_path"] == "raw/notes/entry.txt"


async def test_symlinks_and_windows_unsafe_names_are_rejected(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    wiki_row = service.state.wiki("starter")
    repo, work, base = service.git.worktree(wiki_row, "setup-symlink")
    try:
        (work / "wiki/link.md").symlink_to("../AGENTS.md")
        service.git.run(work, "add", "wiki/link.md")
        service.git.run(work, "commit", "-m", "Add direct-pushed symlink")
        service.git._push_commit(wiki_row, repo, work, base, validate_content=False)
    finally:
        service.git.cleanup(repo, work)

    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        # Symlink is hidden from PROPFIND and cannot be fetched via GET.
        listing = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki", headers={**owner, "Depth": "1"})).content
        )
        assert f"{DAV_PREFIX}/starter/wiki/link.md" not in listing
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/link.md", headers=owner)).status_code == 404

        # Windows reserved names and control characters (including newline in MOVE Destination) are rejected with 400.
        assert (await client.put(f"{DAV_PREFIX}/starter/wiki/CON.md", headers=owner, content=b"x")).status_code == 400
        assert (
            await client.put(f"{DAV_PREFIX}/starter/wiki/bad%07ctrl.md", headers=owner, content=b"x")
        ).status_code == 400
        bad_move = await client.request(
            "MOVE",
            f"{DAV_PREFIX}/starter/wiki/index.md",
            headers={**owner, "Destination": f"{DAV_PREFIX}/starter/wiki/bad%0Atrailer.md"},
        )
        assert bad_move.status_code == 400


async def test_dav_oidc_uses_standard_openid_scope_and_enforces_client_id(settings, service):
    dav_settings = _dav_settings(settings, dav_oidc_client_id="wiki-desktop")
    await service.create("owner", "starter", "Starter")
    app = create_app(dav_settings, service, DavFixtureVerifier())

    # Replace dav_oidc with an in-memory verifier simulating Pocket ID's RFC 8707
    # standard-scope token (aud=wiki-desktop, scope=openid offline_access, no wiki:access).
    from wiki_hub.dav import WikiDav

    dav_instance = next(
        route.endpoint.__self__
        for route in app.routes
        if hasattr(route, "endpoint") and isinstance(getattr(route.endpoint, "__self__", None), WikiDav)
    )
    assert dav_instance.dav_oidc is not None
    assert dav_instance.dav_oidc.required_scopes == ["openid"]

    class DesktopOnlyVerifier(TokenVerifier):
        async def verify_token(self, token):
            if token == "desktop-valid":
                return AccessToken(
                    token=token,
                    client_id="wiki-desktop",
                    subject="owner",
                    scopes=["openid", "offline_access"],
                    claims={"sub": "owner", "client_id": "wiki-desktop", "iss": dav_settings.oidc_issuer},
                )
            if token == "wrong-client":
                return AccessToken(
                    token=token,
                    client_id="other-client",
                    subject="owner",
                    scopes=["openid", "offline_access"],
                    claims={"sub": "owner", "client_id": "other-client", "iss": dav_settings.oidc_issuer},
                )
            return None

    dav_instance.dav_oidc = DesktopOnlyVerifier()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        # Desktop token without wiki:access works on DAV endpoints...
        ok = await client.get("/graph/v1.0/me/drives", headers={"Authorization": "Bearer desktop-valid"})
        assert ok.status_code == 200
        # ...is rejected by the regular REST/MCP API (audience isolation)...
        api_denied = await client.get("/api/wikis", headers={"Authorization": "Bearer desktop-valid"})
        assert api_denied.status_code == 401
        # ...and a token whose client_id does not match WIKI_DAV_OIDC_CLIENT_ID is rejected on DAV.
        wrong = await client.get("/graph/v1.0/me/drives", headers={"Authorization": "Bearer wrong-client"})
        assert wrong.status_code == 401


async def test_dav_oidc_tried_before_api_verifier_and_nosniff_and_snapshot_cache(settings, service, monkeypatch):
    dav_settings = _dav_settings(settings, dav_oidc_client_id="wiki-desktop")
    await service.create("owner", "starter", "Starter")

    api_calls: list[str] = []

    class CountingApiVerifier(DavFixtureVerifier):
        async def verify_token(self, token):
            api_calls.append(token)
            return await super().verify_token(token)

    app = create_app(dav_settings, service, CountingApiVerifier())

    from wiki_hub.dav import WikiDav

    dav_instance = next(
        route.endpoint.__self__
        for route in app.routes
        if hasattr(route, "endpoint") and isinstance(getattr(route.endpoint, "__self__", None), WikiDav)
    )

    class DesktopOnlyVerifier(TokenVerifier):
        async def verify_token(self, token):
            if token == "desktop-valid":
                return AccessToken(
                    token=token,
                    client_id="wiki-desktop",
                    subject="owner",
                    scopes=["openid", "offline_access"],
                    claims={"sub": "owner", "client_id": "wiki-desktop", "iss": dav_settings.oidc_issuer},
                )
            return None

    dav_instance.dav_oidc = DesktopOnlyVerifier()

    sync_calls = 0
    build_calls = 0
    orig_sync = service.git.sync
    orig_build = dav_instance._build_tree_snapshot

    def counting_sync(wiki_row):
        nonlocal sync_calls
        sync_calls += 1
        return orig_sync(wiki_row)

    def counting_build(repo, head):
        nonlocal build_calls
        build_calls += 1
        return orig_build(repo, head)

    monkeypatch.setattr(service.git, "sync", counting_sync)
    monkeypatch.setattr(dav_instance, "_build_tree_snapshot", counting_build)

    hdrs = {"Authorization": "Bearer desktop-valid"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        # 1. dav_oidc succeeds without invoking the MCP/REST verifier (no audience-mismatch log spam).
        r1 = await client.request("PROPFIND", f"{DAV_PREFIX}/starter", headers={**hdrs, "Depth": "1"})
        assert r1.status_code == 207
        assert api_calls == []
        assert sync_calls == 1
        assert build_calls == 1

        # 2. Subsequent directory PROPFINDs within the sync TTL reuse both sync and immutable tree cache.
        r2 = await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki", headers={**hdrs, "Depth": "1"})
        r3 = await client.request("PROPFIND", f"{DAV_PREFIX}/starter/raw", headers={**hdrs, "Depth": "1"})
        assert r2.status_code == 207 and r3.status_code == 207
        assert sync_calls == 1
        assert build_calls == 1

        # 3. GET emits X-Content-Type-Options: nosniff.
        g = await client.get(f"{DAV_PREFIX}/starter/wiki/index.md", headers=hdrs)
        assert g.status_code == 200
        assert g.headers.get("x-content-type-options") == "nosniff"

        # 4. A DAV PUT commits a new head and immediately invalidates the cache on the next PROPFIND.
        put = await client.put(
            f"{DAV_PREFIX}/starter/wiki/cached-check.md",
            headers={**hdrs, "If-None-Match": "*"},
            content=b"# Cached check\n",
        )
        assert put.status_code == 201
        r4 = await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki", headers={**hdrs, "Depth": "1"})
        assert r4.status_code == 207
        assert "cached-check.md" in r4.text
        assert build_calls == 2


async def test_webfinger_fallback_scopes_match_primary_verifier_when_dedicated_client_unset(settings, service):
    import time
    from unittest.mock import AsyncMock

    from joserfc import jwk, jwt

    from wiki_hub.auth import create_verifier

    fallback_settings = _dav_settings(settings, dav_oidc_client_id="", dav_oidc_scopes=())
    await service.create("owner", "starter", "Starter")

    key = jwk.RSAKey.generate_key(2048, parameters={"kid": "dav-fallback-key"})
    verifier = create_verifier(fallback_settings)
    verifier._fetch_jwks = AsyncMock(return_value={"keys": [key.as_dict(private=False)]})
    app = create_app(fallback_settings, service, verifier)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=fallback_settings.public_url
    ) as client:
        wf = await client.get(
            "/.well-known/webfinger",
            params={"resource": fallback_settings.public_url, "rel": "http://openid.net/specs/connect/1.0/issuer"},
        )
        assert wf.status_code == 200
        props = wf.json()["properties"]
        assert props["http://opencloud.eu/ns/oidc/client_id"] == fallback_settings.oidc_client_id
        advertised_scopes = props["http://opencloud.eu/ns/oidc/scopes"]
        assert advertised_scopes == ["openid", "offline_access", "wiki:access"]

        now = int(time.time())
        good_token = jwt.encode(
            {"alg": "RS256", "typ": "at+jwt", "kid": "dav-fallback-key"},
            {
                "iss": fallback_settings.oidc_issuer,
                "aud": fallback_settings.oidc_audience,
                "sub": "owner",
                "client_id": props["http://opencloud.eu/ns/oidc/client_id"],
                "scope": " ".join(advertised_scopes),
                "iat": now,
                "exp": now + 900,
            },
            key,
            algorithms=["RS256"],
        )
        ok = await client.get("/graph/v1.0/me/drives", headers={"Authorization": f"Bearer {good_token}"})
        assert ok.status_code == 200

        # A token missing wiki:access is still rejected when no dedicated desktop client is configured.
        missing_scope = jwt.encode(
            {"alg": "RS256", "typ": "at+jwt", "kid": "dav-fallback-key"},
            {
                "iss": fallback_settings.oidc_issuer,
                "aud": fallback_settings.oidc_audience,
                "sub": "owner",
                "client_id": props["http://opencloud.eu/ns/oidc/client_id"],
                "scope": "openid offline_access",
                "iat": now,
                "exp": now + 900,
            },
            key,
            algorithms=["RS256"],
        )
        rejected = await client.get("/graph/v1.0/me/drives", headers={"Authorization": f"Bearer {missing_scope}"})
        assert rejected.status_code == 401

        # Explicit legacy scope overrides do not abort startup and always guarantee the active verifier's scopes.
        legacy_fallback = _dav_settings(settings, dav_oidc_client_id="", dav_oidc_scopes=("openid", "offline_access"))
        assert legacy_fallback.effective_dav_oidc_scopes == ("openid", "offline_access", "wiki:access")
        wiki_only = _dav_settings(settings, dav_oidc_client_id="", dav_oidc_scopes=("wiki:access",))
        assert wiki_only.effective_dav_oidc_scopes == ("openid", "wiki:access")
        dedicated_no_openid = _dav_settings(
            settings, dav_oidc_client_id="wiki-desktop", dav_oidc_scopes=("offline_access",)
        )
        assert dedicated_no_openid.effective_dav_oidc_scopes == ("openid", "offline_access")

        override_settings = _dav_settings(settings, dav_oidc_client_id="", dav_oidc_scopes=("openid", "custom"))
        override_app = create_app(override_settings, service, verifier)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=override_app), base_url=override_settings.public_url
        ) as override_client:
            wf_override = await override_client.get(
                "/.well-known/webfinger",
                params={"resource": override_settings.public_url},
            )
            assert wf_override.status_code == 200
            override_scopes = wf_override.json()["properties"]["http://opencloud.eu/ns/oidc/scopes"]
            assert override_scopes == ["openid", "custom", "wiki:access"]
            override_token = jwt.encode(
                {"alg": "RS256", "typ": "at+jwt", "kid": "dav-fallback-key"},
                {
                    "iss": override_settings.oidc_issuer,
                    "aud": override_settings.oidc_audience,
                    "sub": "owner",
                    "client_id": override_settings.oidc_client_id,
                    "scope": " ".join(override_scopes),
                    "iat": now,
                    "exp": now + 900,
                },
                key,
                algorithms=["RS256"],
            )
            assert (
                await override_client.get(
                    "/graph/v1.0/me/drives", headers={"Authorization": f"Bearer {override_token}"}
                )
            ).status_code == 200


async def test_git_blob_sha256_checksums_cache_and_oc_checksum_headers(settings, service, monkeypatch):
    import hashlib

    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")

    # Commit non-empty files in wiki/, output/, and reference/, a 0-byte file,
    # and a literal LFS-pointer text file inside wiki/ (which must NOT be treated as LFS).
    wiki_row = service.state.wiki("starter")
    repo, work, base = service.git.worktree(wiki_row, "setup-checksums")
    ref_bytes = b"# Extracted Reference\n\nLine 1.\n"
    out_bytes = b"Summary output bytes\n"
    pointer_text = (
        b"version https://git-lfs.github.com/spec/v1\n"
        b"oid sha256:" + b"a" * 64 + b"\n"
        b"size 12345\n"
    )
    try:
        (work / "reference").mkdir(exist_ok=True)
        (work / "output").mkdir(exist_ok=True)
        (work / "reference/doc.md").write_bytes(ref_bytes)
        (work / "output/report.txt").write_bytes(out_bytes)
        (work / "wiki/empty.md").write_bytes(b"")
        (work / "wiki/pointer-example.txt").write_bytes(pointer_text)
        service.git.run(
            work,
            "add",
            "reference/doc.md",
            "output/report.txt",
            "wiki/empty.md",
            "wiki/pointer-example.txt",
        )
        service.git.run(work, "commit", "-m", "Add checksum fixtures")
        service.git.run(work, "push", "origin", "HEAD:main")
        service.git.sync(wiki_row)
    finally:
        service.git.cleanup(repo, work)

    hash_calls: list[list[str]] = []
    orig_hash_blobs = service.git.hash_blobs

    def counting_hash_blobs(repo_path, oids):
        batch = list(oids)
        hash_calls.append(batch)
        return orig_hash_blobs(repo_path, batch)

    monkeypatch.setattr(service.git, "hash_blobs", counting_hash_blobs)

    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        wiki_listing = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki", headers={**owner, "Depth": "1"})).content
        )
        ref_listing = _parse_propfind(
            (
                await client.request("PROPFIND", f"{DAV_PREFIX}/starter/reference", headers={**owner, "Depth": "1"})
            ).content
        )
        out_listing = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/output", headers={**owner, "Depth": "1"})).content
        )

        # Every non-empty Git-tracked file emits SHA256:<hex> in <oc:checksums>.
        assert ref_listing[f"{DAV_PREFIX}/starter/reference/doc.md"]["checksum"] == (
            f"SHA256:{hashlib.sha256(ref_bytes).hexdigest()}"
        )
        assert out_listing[f"{DAV_PREFIX}/starter/output/report.txt"]["checksum"] == (
            f"SHA256:{hashlib.sha256(out_bytes).hexdigest()}"
        )
        assert wiki_listing[f"{DAV_PREFIX}/starter/wiki/index.md"]["checksum"].startswith("SHA256:")
        assert wiki_listing[f"{DAV_PREFIX}/starter/wiki/empty.md"]["size"] == "0"
        assert wiki_listing[f"{DAV_PREFIX}/starter/wiki/empty.md"]["checksum"] == ""

        # Literal LFS-pointer text in wiki/ stays a regular Git blob with its literal SHA-256 and size.
        ptr_entry = wiki_listing[f"{DAV_PREFIX}/starter/wiki/pointer-example.txt"]
        assert ptr_entry["size"] == str(len(pointer_text))
        assert ptr_entry["checksum"] == f"SHA256:{hashlib.sha256(pointer_text).hexdigest()}"

        # Full GET emits OC-Checksum; 206 Range GET omits it.
        full_get = await client.get(f"{DAV_PREFIX}/starter/reference/doc.md", headers=owner)
        assert full_get.status_code == 200
        assert full_get.headers["oc-checksum"] == f"SHA256:{hashlib.sha256(ref_bytes).hexdigest()}"

        range_get = await client.get(
            f"{DAV_PREFIX}/starter/reference/doc.md",
            headers={**owner, "Range": "bytes=0-4"},
        )
        assert range_get.status_code == 206
        assert "oc-checksum" not in range_get.headers

        # PUT rejects mismatched OC-Checksum with 400 and accepts matching OC-Checksum.
        body = b"# Checksummed upload\n"
        body_sha = hashlib.sha256(body).hexdigest()
        bad_put = await client.put(
            f"{DAV_PREFIX}/starter/wiki/checked.md",
            headers={**owner, "OC-Checksum": "SHA256:" + "0" * 64},
            content=body,
        )
        assert bad_put.status_code == 400
        assert (await client.get(f"{DAV_PREFIX}/starter/wiki/checked.md", headers=owner)).status_code == 404

        good_put = await client.put(
            f"{DAV_PREFIX}/starter/wiki/checked.md",
            headers={**owner, "OC-Checksum": f"SHA256:{body_sha}"},
            content=body,
        )
        assert good_put.status_code == 201
        assert good_put.headers["oc-checksum"] == f"SHA256:{body_sha}"
        assert len(hash_calls) == 1

        # Rebuilding the snapshot after PUT reuses persisted blob_hashes without re-hashing unchanged or uploaded OIDs.
        checked_prop = _parse_propfind(
            (
                await client.request(
                    "PROPFIND", f"{DAV_PREFIX}/starter/wiki/checked.md", headers={**owner, "Depth": "0"}
                )
            ).content
        )
        assert checked_prop[f"{DAV_PREFIX}/starter/wiki/checked.md"]["checksum"] == f"SHA256:{body_sha}"
        assert len(hash_calls) == 1

    # A fresh app/WikiDav instance (simulating container restart) serves all existing OIDs from dav-spike.db.
    restarted_app = create_app(dav_settings, service, DavFixtureVerifier())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=restarted_app), base_url=dav_settings.public_url
    ) as client:
        restarted_ref = _parse_propfind(
            (
                await client.request("PROPFIND", f"{DAV_PREFIX}/starter/reference", headers={**owner, "Depth": "1"})
            ).content
        )
        assert restarted_ref[f"{DAV_PREFIX}/starter/reference/doc.md"]["checksum"] == (
            f"SHA256:{hashlib.sha256(ref_bytes).hexdigest()}"
        )
        assert len(hash_calls) == 1


async def test_directory_etags_include_protocol_epoch_for_nested_trees(settings, service, monkeypatch):
    import hashlib

    from wiki_hub import dav as dav_mod

    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")

    wiki_row = service.state.wiki("starter")
    repo, work, _ = service.git.worktree(wiki_row, "setup-nested-output")
    try:
        sub = work / "output" / "workfiles" / "ffe"
        sub.mkdir(parents=True)
        (sub / "items.tsv").write_bytes(b"col1\tcol2\n1\t2\n")
        (sub / "notes.md").write_bytes(b"# FFE\n")
        service.git.run(work, "add", "output/workfiles/ffe/items.tsv", "output/workfiles/ffe/notes.md")
        service.git.run(work, "commit", "-m", "Add nested output/workfiles/ffe")
        service.git.run(work, "push", "origin", "HEAD:main")
        service.git.sync(wiki_row)
        raw_ffe_tree_oid = service.git.run(work, "rev-parse", "HEAD:output/workfiles/ffe").decode().strip()
        raw_parent_tree_oid = service.git.run(work, "rev-parse", "HEAD:output/workfiles").decode().strip()
    finally:
        service.git.cleanup(repo, work)

    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        parent_resp = await client.request(
            "PROPFIND", f"{DAV_PREFIX}/starter/output/workfiles", headers={**owner, "Depth": "1"}
        )
        parent_prop = _parse_propfind(parent_resp.content)
        ffe_resp = await client.request(
            "PROPFIND", f"{DAV_PREFIX}/starter/output/workfiles/ffe", headers={**owner, "Depth": "1"}
        )
        ffe_prop = _parse_propfind(ffe_resp.content)

    parent_key = f"{DAV_PREFIX}/starter/output/workfiles/"
    ffe_key = f"{DAV_PREFIX}/starter/output/workfiles/ffe/"
    parent_etag = parent_prop[parent_key]["etag"]
    ffe_etag = parent_prop[ffe_key]["etag"]
    assert ffe_etag == ffe_prop[ffe_key]["etag"]
    # Directory ETags must include DAV_ETAG_EPOCH so upgrades re-walk stale parent ETags.
    assert parent_etag != raw_parent_tree_oid
    assert ffe_etag != raw_ffe_tree_oid
    assert ffe_etag == hashlib.sha256(
        f"{dav_mod.DAV_ETAG_EPOCH}|{dav_mod.PERM_READ_WRITE}|{raw_ffe_tree_oid}".encode()
    ).hexdigest()[:32]
    assert ffe_prop[f"{DAV_PREFIX}/starter/output/workfiles/ffe/items.tsv"]["checksum"] == (
        f"SHA256:{hashlib.sha256(b'col1\tcol2\n1\t2\n').hexdigest()}"
    )
    assert ffe_prop[f"{DAV_PREFIX}/starter/output/workfiles/ffe/notes.md"]["checksum"] == (
        f"SHA256:{hashlib.sha256(b'# FFE\n').hexdigest()}"
    )

    # Bumping DAV_ETAG_EPOCH changes root, wiki, and subdirectory ETags deterministically.
    monkeypatch.setattr(dav_mod, "DAV_ETAG_EPOCH", "v999")
    app2 = create_app(dav_settings, service, DavFixtureVerifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url=dav_settings.public_url) as client:
        bumped_resp = await client.request(
            "PROPFIND", f"{DAV_PREFIX}/starter/output/workfiles", headers={**owner, "Depth": "1"}
        )
        bumped = _parse_propfind(bumped_resp.content)
    assert bumped[parent_key]["etag"] != parent_etag
    assert bumped[ffe_key]["etag"] != ffe_etag


async def test_snapshot_prunes_virtual_dirs_colliding_with_tracked_files(settings, service):
    from wiki_hub.dav import DavState

    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        assert (await client.request("MKCOL", f"{DAV_PREFIX}/starter/wiki/collide", headers=owner)).status_code == 201
        assert (
            await client.request("MKCOL", f"{DAV_PREFIX}/starter/wiki/collide/sub", headers=owner)
        ).status_code == 201

    # Commit a tracked file at wiki/collide outside DAV.
    wiki_row = service.state.wiki("starter")
    repo, work, _ = service.git.worktree(wiki_row, "setup-vdir-collision")
    try:
        (work / "wiki" / "collide").write_bytes(b"now a file\n")
        service.git.run(work, "add", "wiki/collide")
        service.git.run(work, "commit", "-m", "Add file at wiki/collide")
        service.git.run(work, "push", "origin", "HEAD:main")
        service.git.sync(wiki_row)
    finally:
        service.git.cleanup(repo, work)

    fresh_app = create_app(dav_settings, service, DavFixtureVerifier())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fresh_app), base_url=dav_settings.public_url
    ) as client:
        wiki_prop = _parse_propfind(
            (await client.request("PROPFIND", f"{DAV_PREFIX}/starter/wiki", headers={**owner, "Depth": "1"})).content
        )
        assert wiki_prop[f"{DAV_PREFIX}/starter/wiki/collide"]["is_dir"] == "false"
        assert f"{DAV_PREFIX}/starter/wiki/collide/" not in wiki_prop
        sub_resp = await client.request(
            "PROPFIND", f"{DAV_PREFIX}/starter/wiki/collide/sub", headers={**owner, "Depth": "0"}
        )
        assert sub_resp.status_code == 404

    assert DavState(dav_settings.state_dir).list_virtual_dirs("owner", "starter") == []


async def test_mkcol_holds_service_lock_across_check_and_add_virtual_dir(settings, service, monkeypatch):
    from wiki_hub.dav import WikiDav

    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    dav = WikiDav(dav_settings, service, DavFixtureVerifier())

    observed_locked = []
    original_add = dav.state.add_virtual_dir

    def spy_add(subject, wiki, path):
        observed_locked.append(service.lock(wiki).locked())
        return original_add(subject, wiki, path)

    monkeypatch.setattr(dav.state, "add_virtual_dir", spy_add)
    resp = await dav._handle_mkcol("owner", "starter", "wiki/locked-dir")
    assert resp.status_code == 201
    assert observed_locked == [True]


async def test_delete_raw_virtual_dir_refused_while_drop_pending(settings, service, tmp_path):
    from conftest import LocalForgejo

    from wiki_hub.service import Service

    gate = asyncio.Event()

    async def slow_runner(work, _job, raw, reference):
        await gate.wait()

    dav_settings = _dav_settings(settings)
    slow_service = Service(dav_settings, LocalForgejo(tmp_path), runner=slow_runner)
    await slow_service.create("owner", "starter", "Starter")
    app = create_app(dav_settings, slow_service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url
        ) as client:
            assert (await client.request("MKCOL", f"{DAV_PREFIX}/starter/raw/inbox", headers=owner)).status_code == 201
            put_resp = await client.put(
                f"{DAV_PREFIX}/starter/raw/inbox/doc.txt",
                headers=owner,
                content=b"pending source\n",
            )
            assert put_resp.status_code == 201
            del_resp = await client.delete(f"{DAV_PREFIX}/starter/raw/inbox", headers=owner)
            assert del_resp.status_code == 403
    finally:
        gate.set()
        if slow_service.tasks:
            await asyncio.gather(*slow_service.tasks, return_exceptions=True)


async def test_move_file_overwriting_dir_removes_descendant_virtual_dirs(settings, service):
    from wiki_hub.dav import DavState

    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        assert (
            await client.put(f"{DAV_PREFIX}/starter/wiki/src.md", headers=owner, content=b"# Source\n")
        ).status_code == 201
        assert (await client.request("MKCOL", f"{DAV_PREFIX}/starter/wiki/target", headers=owner)).status_code == 201
        assert (
            await client.request("MKCOL", f"{DAV_PREFIX}/starter/wiki/target/nested", headers=owner)
        ).status_code == 201

        move_resp = await client.request(
            "MOVE",
            f"{DAV_PREFIX}/starter/wiki/src.md",
            headers={
                **owner,
                "Destination": f"{dav_settings.public_url}{DAV_PREFIX}/starter/wiki/target",
                "Overwrite": "T",
            },
        )
        assert move_resp.status_code == 204

    assert DavState(dav_settings.state_dir).list_virtual_dirs("owner", "starter") == []


async def test_worktree_file_etag_ignores_lfs_pointer_like_files_in_wiki(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")

    pointer_like = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 42\n"
    wiki_row = service.state.wiki("starter")
    repo, work, _ = service.git.worktree(wiki_row, "setup-wiki-pointer-like")
    try:
        (work / "wiki" / "pointer.md").write_bytes(pointer_like)
        service.git.run(work, "add", "wiki/pointer.md")
        service.git.run(work, "commit", "-m", "Add LFS-pointer-like markdown in wiki/")
        service.git.run(work, "push", "--no-verify", "origin", "HEAD:main")
        service.git.sync(wiki_row)
    finally:
        service.git.cleanup(repo, work)

    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        prop = _parse_propfind(
            (
                await client.request(
                    "PROPFIND", f"{DAV_PREFIX}/starter/wiki/pointer.md", headers={**owner, "Depth": "0"}
                )
            ).content
        )
        prop_etag = prop[f"{DAV_PREFIX}/starter/wiki/pointer.md"]["etag"]
        assert len(prop_etag) == 40
        assert prop_etag != "a" * 64

        update_resp = await client.put(
            f"{DAV_PREFIX}/starter/wiki/pointer.md",
            headers={**owner, "If-Match": f'"{prop_etag}"'},
            content=b"# Replaced\n",
        )
        assert update_resp.status_code == 204


async def test_raw_drop_rejects_empty_file_and_overlong_utf8_filename(settings, service):
    dav_settings = _dav_settings(settings)
    await service.create("owner", "starter", "Starter")
    app = create_app(dav_settings, service, DavFixtureVerifier())
    owner = {"Authorization": "Bearer owner-token"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=dav_settings.public_url) as client:
        empty_resp = await client.put(f"{DAV_PREFIX}/starter/raw/empty.txt", headers=owner, content=b"")
        assert empty_resp.status_code == 400

        # 80 CJK characters (240 UTF-8 bytes + 4 bytes for ".txt" > 222-byte limit, while <= 120 chars).
        overlong = ("漢" * 80) + ".txt"
        long_resp = await client.put(
            f"{DAV_PREFIX}/starter/raw/{overlong}",
            headers=owner,
            content=b"Synthetic content",
        )
        assert long_resp.status_code == 400

    assert service.state.jobs("starter") == []
