"""Exercise the real Hub over HTTP with disposable Git storage and a fake model."""

import asyncio
import base64
import hashlib
import io
import json
import os
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx
import uvicorn
from fastmcp.server.auth import AccessToken, TokenVerifier

from wiki_hub.config import Settings
from wiki_hub.forgejo import Forgejo
from wiki_hub.server import create_app
from wiki_hub.service import Service


class LocalForgejo:
    username = staticmethod(Forgejo.username)

    def __init__(self, directory):
        self.directory = directory

    def ensure_owner(self, _subject):
        return "owner"

    def ensure_storage(self, _slug):
        return "storage"

    def create_repository(self, _owner, slug):
        path = self.directory / (slug + ".git")
        subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(path)],
                       capture_output=True, check=True)
        return {"id": 1}

    def repository_url(self, _owner, slug, public=False):
        return str(self.directory / (slug + ".git"))

    def project_repository_access(self, *args):
        pass

    def revoke_repository_credentials(self, *args):
        pass

    def set_collaborator(self, *args):
        pass

    def revoke_copies(self, *args):
        pass

    def set_archived(self, *args):
        pass


class FixtureVerifier(TokenVerifier):
    def __init__(self):
        super().__init__(required_scopes=["wiki:access"])

    async def verify_token(self, token):
        if token == "synthetic-owner-token":
            return AccessToken(token=token, client_id="qualification", subject="owner",
                               scopes=["wiki:access"], claims={"sub": "owner"})
        return None


def oom_kills():
    events = Path("/sys/fs/cgroup/memory.events").read_text().splitlines()
    return int(dict(line.split() for line in events)["oom_kill"])


def docx():
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '''<?xml version="1.0"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Override PartName="/word/document.xml"
ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>''')
        archive.writestr("_rels/.rels", '''<?xml version="1.0"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
Target="word/document.xml"/></Relationships>''')
        archive.writestr("word/document.xml", '''<?xml version="1.0"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
<w:p><w:r><w:t>Synthetic lantern workshop opens at 09:30.</w:t></w:r></w:p>
</w:body></w:document>''')
    return result.getvalue()


async def qualify(directory):
    release = asyncio.Event()
    running = asyncio.Event()
    model_runs = []

    async def runner(work, job, raw, reference):
        model_runs.append({"id": job["id"], "wiki": job["wiki"]})
        if job["wiki"] == "control":
            running.set()
            await release.wait()
        extracted = (work / reference).read_text()
        (work / "wiki/workshop.md").write_text(
            f"# Workshop\n\nSynthetic workshop source.\n\nSource: [{raw}](../{quote(raw)})\n\n"
            f"Reference: [{reference}](../{reference})\n\n" + extracted.replace(
                f"Source: {raw}\n", f"Source: `{raw}`\n"))
        (work / "wiki/index.md").write_text("# Workshop\n\n[Workshop](workshop.md)\n")

    settings = Settings(
        state_dir=directory / "state", workspace_dir=directory / "workspaces",
        public_url="http://127.0.0.1:8000", oidc_issuer="https://id.example.test",
        oidc_audience="http://127.0.0.1:8000/mcp", oidc_client_id="wiki-cli", owner_subject="owner",
        forgejo_url="https://git.example.test", forgejo_public_url="https://git.example.test",
        forgejo_username="operator", forgejo_password="synthetic-backend-password",
        extraction_url=os.environ["WIKI_EXTRACTION_URL"], upload_limit=32 * 1024 * 1024,
    )
    service = Service(settings, LocalForgejo(directory), runner=runner)
    app = create_app(settings, service, FixtureVerifier())
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=8000, log_level="warning"))
    server_task = asyncio.create_task(server.serve())
    receipt = {"scope": "real Hub HTTP/Service/Git, real extraction tools, synthetic sources and fake model",
               "pid": os.getpid(), "oom_kills_before": oom_kills(),
               "memory_max": int(Path("/sys/fs/cgroup/memory.max").read_text()),
               "swap_max": int(Path("/sys/fs/cgroup/memory.swap.max").read_text())}
    try:
        assert receipt["memory_max"] == 512 * 1024 * 1024 and receipt["swap_max"] == 0, receipt
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8000", timeout=30,
                                     headers={"Authorization": "Bearer synthetic-owner-token"}) as client:
            for _ in range(200):
                if server.started:
                    break
                await asyncio.sleep(.05)
            assert server.started, "Hub HTTP server did not start"

            async def call(method, path, **kwargs):
                response = await client.request(method, path, **kwargs)
                response.raise_for_status()
                return response.json()

            async def submit(wiki, name, data):
                return await call("POST", f"/api/wikis/{wiki}/submissions", json={
                    "filename": name, "content_base64": base64.b64encode(data).decode(),
                    "submission_id": name,
                })

            async def terminal(job_id, timeout=180):
                end = time.monotonic() + timeout
                while time.monotonic() < end:
                    job = await call("GET", "/api/jobs/" + job_id)
                    if job["status"] not in {"queued", "running", "publishing"}:
                        return job
                    await asyncio.sleep(.2)
                raise AssertionError(f"Job {job_id} did not reach a terminal status")

            for wiki in ("overload", "control"):
                await call("POST", "/api/wikis", json={"slug": wiki, "title": wiki.title()})
            control = await submit("control", "control.txt", b"Synthetic workshop opens at 09:30.")
            await asyncio.wait_for(running.wait(), 30)
            before_pid = os.getpid()
            overload_data = Path("/inputs/overload.pdf").read_bytes()
            health = {"ok": 0, "failed": 0, "authenticated_reads": 0}
            sampling = True

            async def sample():
                while sampling:
                    try:
                        await call("GET", "/health")
                        health["ok"] += 1
                        await call("GET", "/api/wikis/control/page", params={"path": "wiki/index.md"})
                        health["authenticated_reads"] += 1
                    except Exception as exc:
                        health["failed"] += 1
                        print(json.dumps({"sampling_error": type(exc).__name__}), flush=True)
                    await asyncio.sleep(.15)

            sample_task = asyncio.create_task(sample())
            try:
                overloaded = await submit("overload", "overload.pdf", overload_data)
                failed = await terminal(overloaded["id"])
            finally:
                sampling = False
                await sample_task
            assert failed["status"] == "failed", failed
            assert not failed.get("revision") and not failed.get("candidate_revision"), failed
            assert "memory" in failed["error"].lower(), failed
            retained = directory / "state/sources" / overloaded["id"] / "overload.pdf"
            digest = hashlib.sha256(overload_data).hexdigest()
            assert hashlib.sha256(retained.read_bytes()).hexdigest() == digest
            assert not any(run["id"] == overloaded["id"] for run in model_runs)
            assert (await call("GET", "/api/jobs/" + control["id"]))["status"] == "running"
            assert health["ok"] > 0 and health["failed"] == 0, health
            assert health["authenticated_reads"] == health["ok"], health
            assert before_pid == os.getpid()
            replay = await submit("overload", "overload.pdf", overload_data)
            assert replay["id"] == overloaded["id"] and replay["status"] == "failed", replay
            receipt["overload"] = {"job": failed, "retained_sha256": digest, "health": health,
                                   "model_runs": 0, "same_submission_job": replay["id"]}
            release.set()
            finished = await terminal(control["id"])
            assert finished["status"] == "completed" and finished["revision"], finished
            receipt["unrelated_job"] = finished
            receipt["normal_sources"] = []
            sources = [("scan.pdf", Path("/inputs/control.pdf").read_bytes()),
                       ("workshop.docx", docx()),
                       ("workshop.eml", b"From: Sender <sender@example.com>\r\nTo: Reader <reader@example.com>\r\n"
                        b"Subject: Synthetic workshop\r\nMIME-Version: 1.0\r\n"
                        b"Content-Type: text/plain; charset=utf-8\r\n"
                        b"\r\nSynthetic lantern workshop opens at 09:30.\r\n")]
            for name, data in sources:
                job = await terminal((await submit("overload", name, data))["id"])
                assert job["status"] == "completed" and job["revision"], job
                raw = f"raw/{job['id']}-{name}"
                response = await client.get("/api/wikis/overload/document", params={
                    "path": raw, "revision": job["revision"]})
                response.raise_for_status()
                assert response.content == data, name
                reference = await call("GET", "/api/wikis/overload/page", params={
                    "path": f"reference/{job['id']}.txt", "revision": job["revision"]})
                assert "09:30" in str(reference), reference
                receipt["normal_sources"].append({"filename": name, "id": job["id"],
                    "revision": job["revision"], "sha256": hashlib.sha256(data).hexdigest()})
            assert len(model_runs) == 4, model_runs
            assert service.state.job(overloaded["id"])["status"] == "failed"
            receipt["model_runs"] = model_runs
            receipt["oom_kills_after"] = oom_kills()
            assert receipt["oom_kills_before"] == receipt["oom_kills_after"]
            print("QUALIFICATION " + json.dumps(receipt, sort_keys=True), flush=True)
    finally:
        release.set()
        server.should_exit = True
        await server_task


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="wiki-qualification-", dir="/tmp") as temporary:
        asyncio.run(qualify(Path(temporary)))
