"""Every REST route, MCP tool and drive method, as callers who may not see or change one private wiki."""

import asyncio
import base64
import json
from dataclasses import replace

import httpx
import pytest
from fastmcp import Client
from fastmcp.server.auth import AccessToken, TokenVerifier

from wiki_hub.dav import DAV_PREFIX
from wiki_hub.mcp import create_mcp
from wiki_hub.server import create_app

WIKI, MISSING = "secretplans", "nosuchwiki"
PRIVATE = ("zanzibarquux", "vault-codeword")  # in the title, purpose, filename, source and page
SOURCE = base64.b64encode(b"Source vault-codeword zanzibarquux").decode()
UNKNOWN = "0" * 32
DAV_METHODS = ("PROPFIND", "GET", "HEAD", "PUT", "DELETE", "MKCOL", "MOVE")
DAV_PATHS = ("", "/wiki", "/wiki/index.md", "/raw/zanzibarquux.txt", "/raw/new.txt", "/output/new.txt")


class People(TokenVerifier):
    def __init__(self):
        super().__init__(required_scopes=["wiki:access"])

    async def verify_token(self, token):
        if token in ("outsider", "revoked", "reader"):
            return AccessToken(token=token, client_id="fixture", subject=token, scopes=["wiki:access"],
                               claims={"sub": token})
        return None


def leaks(text):
    return any(word in text.lower() for word in PRIVATE)


async def private_wiki(service):
    await service.create("owner", WIKI, "Zanzibarquux plans", "vault-codeword purpose")
    await service.create("owner", "open", "Open")
    for person in ("revoked", "reader"):
        await service.share("owner", WIKI, person, "contribute")
    for person in ("outsider", "revoked", "reader"):
        await service.share("owner", "open", person, "write")
    job = await service.ingest("revoked", WIKI, "zanzibarquux.txt", SOURCE, submission_id="1" * 32)
    await asyncio.gather(*service.tasks)
    assert (await service.job("owner", job["id"]))["status"] == "completed"
    link = await service.upload_link("revoked", WIKI, "late.txt")
    await service.share("owner", WIKI, "revoked", "none")
    await service.share("owner", WIKI, "reader", "read")
    revision = (await service.history("owner", WIKI))[0]["revision"]
    return job["id"], revision, "/upload/" + link["put_url"].rsplit("/", 1)[1]


def reads(revision):
    return ["pages", "tree", "jobs", "history", "access", "archive", "copy-access", "settings",
            "page?path=wiki/index.md", f"page?path=wiki/workshop.md&revision={revision}", "search?q=workshop",
            "document?path=raw/zanzibarquux.txt", f"document?path=raw/zanzibarquux.txt&revision={revision}",
            f"ownership?operation_id={UNKNOWN}", "submissions/" + "1" * 32]


def writes(revision):
    source = {"filename": "a.txt", "content_base64": SOURCE}
    return [("trash", {}), ("restore", {}), ("upload-links", {"filename": "a.txt"}), ("extract", source),
            ("ownership", {"owner": "outsider", "operation_id": UNKNOWN, "expected_owner": "owner",
                           "expected_version": 1}),
            ("maintenance", {"instructions": "Tidy", "submission_id": UNKNOWN}), ("ingest", source),
            ("refile", {"source": "raw/zanzibarquux.txt", "destination": "raw/b.txt"}),
            ("submissions", {**source, "submission_id": UNKNOWN}), ("archive", {"archived": True}),
            ("settings", {"description": "Changed"}), ("settings", {"local_copies": False}),
            ("rollback", {"revision": revision}), ("share", {"subject": "outsider", "role": "admin"}),
            ("unshare", {"subject": "reader"}), ("clone", {"write": True})]


def malformed():
    """Refusals of the input itself must not depend on whether the wiki exists."""
    transfer = {"owner": "outsider", "operation_id": UNKNOWN, "expected_owner": "owner", "expected_version": 1}
    return [("ownership", {**transfer, "owner": "agent:x"}), ("ownership", {**transfer, "operation_id": "x"}),
            ("ownership", {**transfer, "expected_version": -1}),
            ("maintenance", {"instructions": "Tidy", "submission_id": UNKNOWN, "backfill_references": "yes"}),
            ("maintenance", {"instructions": "", "submission_id": ""}), ("clone", {"write": "yes"}),
            ("ingest", {"filename": "", "content_base64": "?"}), ("refile", {"source": "x", "destination": "y"}),
            ("share", {"subject": "", "role": "none"}), ("rollback", {"revision": "x"})]


def state(service):
    return service.state.wiki(WIKI), service.state.grants(WIKI), service.git.settings and [
        (path.name, path.read_text()) for path in service.forgejo.directory.glob(WIKI + ".git/refs/heads/*")]


@pytest.mark.parametrize("status", ["ready", "archived", "trashed"])
@pytest.mark.parametrize("caller", ["outsider", "revoked", "agent", "anonymous"])
async def test_a_caller_without_access_learns_and_changes_nothing(service, settings, caller, status):
    settings = replace(settings, dav_enabled=True, dav_oidc_client_id="OpenCloudDesktop")
    job, revision, upload = await private_wiki(service)
    token = caller
    if caller == "agent":  # its owner may open the wiki; the agent itself was never granted it
        agent = await service.add_agent("owner", "Helper")
        await service.share("owner", "open", agent["id"], "read")
        token = agent["credential"]
    if status != "ready":
        await service.archive("owner", WIKI, True)
    if status == "trashed":
        await service.trash("owner", WIKI)
    before, problems = state(service), []
    headers = {} if caller == "anonymous" else {"Authorization": f"Bearer {token}"}
    app = create_app(settings, service, People())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        async def refused(method, url, **kwargs):
            answer = await client.request(method, url, headers={**headers, **kwargs.pop("extra", {})}, **kwargs)
            if answer.status_code < 400 or answer.status_code >= 500 or leaks(answer.text):
                problems.append((method, url, answer.status_code, answer.text[:200]))
            return answer.status_code, answer.text

        calls = [("GET", operation, None) for operation in reads(revision)]
        calls += [("POST", operation, body) for operation, body in writes(revision) + malformed()]
        calls += [("POST", "clone", {"write": False}), ("GET", "short-name", None), ("DELETE", "", {"confirm": WIKI}),
                  ("PATCH", "", {"title": "X", "expected_title": "Zanzibarquux plans"}),
                  ("PATCH", "short-name", {"short_name": "taken", "expected_short_name": WIKI,
                                           "expected_name_version": 0})]
        for method, operation, body in calls:
            real, missing = [await refused(method, f"/api/wikis/{wiki}/{operation}".rstrip("/"), json=body)
                             for wiki in (WIKI, MISSING)]
            if real != missing:
                problems.append(("differs from a missing wiki", method, operation, real, missing))
        await refused("GET", f"/api/jobs/{job}")
        await refused("POST", f"/api/jobs/{job}/undo", json={})
        if caller == "revoked":
            await refused("PUT", upload, content=b"late")
        for url in ("/api/search?q=zanzibarquux", "/api/search?q=workshop", "/api/wikis?include_archived=true",
                    "/api/wikis?trash=true", "/api/me/access", "/api/me/inbox", "/api/creation-attempts"):
            answer = await client.get(url, headers=headers)
            if leaks(answer.text) or WIKI in answer.text:
                problems.append(("GET", url, answer.status_code, answer.text[:200]))
        for method in DAV_METHODS:
            for path in DAV_PATHS:
                real, missing = [await refused(method, f"{DAV_PREFIX}/{wiki}{path}", content=b"x", extra={
                    "Depth": "1", "Destination": f"{settings.public_url}{DAV_PREFIX}/open/wiki/moved.md"})
                                 for wiki in (WIKI, MISSING)]
                if real != missing:
                    problems.append(("differs from a missing wiki", method, path, real, missing))
        # A move compares two wikis; it must not say whether the other name exists.
        moves = [await refused("MOVE", f"{DAV_PREFIX}/{source}/wiki/index.md", extra={
                     "Destination": f"{settings.public_url}{DAV_PREFIX}/{target}/wiki/moved.md"})
                 for source, target in (("open", WIKI), ("open", MISSING), (WIKI, "open"), (MISSING, "open"))]
        if len(set(moves)) != 1:
            problems.append(("MOVE reveals a wiki", moves))
    if caller != "anonymous":
        subject = agent["id"] if caller == "agent" else caller
        arguments = {"wiki": WIKI, "path": "wiki/workshop.md", "query": "workshop", "filename": "a.txt",
                     "content_base64": SOURCE, "instructions": "Tidy", "submission_id": UNKNOWN, "job_id": job,
                     "source": "raw/zanzibarquux.txt", "destination": "raw/b.txt"}
        async with Client(create_mcp(service, subject_provider=lambda: subject)) as client:
            for tool in await client.list_tools():
                chosen = {name: arguments[name] for name in tool.input_schema["properties"] if name in arguments}
                answers = []
                for wiki in (WIKI, MISSING):
                    named = {**chosen, "wiki": wiki} if "wiki" in chosen else chosen
                    result = await client.call_tool(tool.name, named, raise_on_error=False)
                    answers.append(json.dumps([getattr(part, "text", "") for part in result.content]))
                    if leaks(answers[-1]) or (named and not result.is_error):
                        problems.append(("MCP", tool.name, answers[-1][:200]))
                if answers[0] != answers[1]:
                    problems.append(("MCP differs from a missing wiki", tool.name, answers))
    assert not problems, "\n".join(map(str, problems))
    assert state(service) == before


async def test_a_reader_changes_nothing(service, settings):
    settings = replace(settings, dav_enabled=True, dav_oidc_client_id="OpenCloudDesktop")
    _job, revision, _upload = await private_wiki(service)
    before, headers = state(service), {"Authorization": "Bearer reader"}
    app = create_app(settings, service, People())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        for operation, body in writes(revision):
            answer = await client.post(f"/api/wikis/{WIKI}/{operation}", headers=headers, json=body)
            assert answer.status_code == 403, (operation, answer.text)
        for method in ("PUT", "DELETE", "MKCOL", "MOVE"):
            for path in DAV_PATHS[2:]:
                answer = await client.request(method, f"{DAV_PREFIX}/{WIKI}{path}", content=b"x", headers={
                    **headers, "Destination": f"{settings.public_url}{DAV_PREFIX}/{WIKI}/wiki/moved.md"})
                assert 400 <= answer.status_code < 500, (method, path, answer.status_code, answer.text)
    assert state(service) == before
