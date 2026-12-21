"""Bounded byte transport to a memory-isolated, storage-free extraction service."""

import argparse
import asyncio
import contextlib
import ctypes
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from .document_pages import NO_CLEAN_COPY, NoCleanCopyError
from .extraction import MAX_EXTRACTION_SECONDS, MAX_IMAGE_BYTES, MAX_TEXT, ExtractionError, UnsupportedFormatError
from .extraction_bundle import (
    MAX_EXTRACTION_ACCOUNTING,
    MAX_SOURCE_PARTS,
    Extraction,
    extract_bundle,
    failed_accounting,
    file_info,
    initial_accounting,
    parse_request,
    request_header,
    request_output,
)
from .gitstore import ContentError
from .visuals import MAX_IMAGES, MAX_VISUAL_BYTES

MAGIC = b"WHX1"
END = b"WHX1-END"
_DONE = object()
CHUNK = 64 * 1024
MAX_ACCOUNTING_BYTES = MAX_TEXT + MAX_EXTRACTION_ACCOUNTING
MAX_HEADER = MAX_ACCOUNTING_BYTES + CHUNK
MAX_DERIVED_BYTES = MAX_IMAGES * MAX_IMAGE_BYTES + MAX_VISUAL_BYTES + CHUNK
MAX_TEXT_BYTES = MAX_TEXT * 4
WALL_SECONDS = MAX_EXTRACTION_SECONDS + 15
MEMORY = "Source extraction exceeded the extraction service memory limit; the original is retained and was not retried."
STOPPED = "Source extraction stopped unexpectedly; the original is retained and was not retried."
UNAVAILABLE = "The extraction service is unavailable; the original is retained and was not retried."
BUSY = "The extraction service remained busy; the original is retained and was not retried."
INVALID = "The extraction service returned an invalid result; nothing was accepted."
PENDING = "Extraction cleanup is pending; purge waits until the extraction service confirms erasure."
TIME = "The shared source extraction time budget was exceeded."
INPUT = ("The originals exceed the {} MiB extraction input limit; "
         "the original is retained and was not extracted.")
log = logging.getLogger(__name__)


class ExtractorBusyError(ExtractionError):
    """The extraction service stayed busy with another run for the whole busy wait."""


async def drain(task):
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            pass
    if not task.cancelled():
        return task.result()


def frame(header):
    data = json.dumps(header, ensure_ascii=True, separators=(",", ":")).encode()
    if len(data) > MAX_HEADER:
        raise ExtractionError(INVALID)
    return MAGIC + len(data).to_bytes(4, "big") + data


class Reader:
    def __init__(self, chunks):
        self.chunks = aiter(chunks)
        self.buffer = b""

    async def take(self, size):
        out = bytearray()
        while len(out) < size:
            if not self.buffer:
                try:
                    self.buffer = await anext(self.chunks)
                except StopAsyncIteration:
                    raise ExtractionError(INVALID) from None
                if not self.buffer:
                    continue
            count = min(size - len(out), len(self.buffer))
            out.extend(self.buffer[:count])
            self.buffer = self.buffer[count:]
        return bytes(out)

    async def header(self):
        if await self.take(len(MAGIC)) != MAGIC:
            raise ExtractionError(INVALID)
        size = int.from_bytes(await self.take(4), "big")
        if not 0 < size <= MAX_HEADER:
            raise ExtractionError(INVALID)
        try:
            value = json.loads(await self.take(size))
        except (ValueError, UnicodeError):
            raise ExtractionError(INVALID) from None
        if not isinstance(value, dict):
            raise ExtractionError(INVALID)
        return value

    async def copy(self, stream, info):
        digest = hashlib.sha256()
        remaining = info["bytes"]
        while remaining:
            chunk = await self.take(min(remaining, CHUNK))
            stream.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        if digest.hexdigest() != info["sha256"]:
            raise ExtractionError(INVALID)

    async def eof(self):
        if self.buffer:
            raise ExtractionError(INVALID)
        async for chunk in self.chunks:
            if chunk:
                raise ExtractionError(INVALID)


def metadata(items, limit, count, oversized=INVALID):
    if not isinstance(items, list) or len(items) > count:
        raise ExtractionError(INVALID)
    total = 0
    for item in items:
        if (not isinstance(item, dict) or not {"bytes", "sha256"}.issubset(item)
                or type(item["bytes"]) is not int or item["bytes"] < 0
                or not isinstance(item["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])):
            raise ExtractionError(INVALID)
        total += item["bytes"]
        if total > limit:
            raise ExtractionError(oversized)
    return items


def accounting(value, expected, *, failed=False, allow_unsupported=False):
    if failed and value == []:
        return ()
    if not isinstance(value, list) or len(value) != len(expected):
        raise ExtractionError(INVALID)
    if len(json.dumps(value, ensure_ascii=True).encode()) > MAX_ACCOUNTING_BYTES:
        raise ExtractionError(INVALID)
    allowed = ({"extracted", "failed", "not-attempted", "unsupported"} if failed
               else {"extracted", "unsupported"} if allow_unsupported else {"extracted"})
    for item, original in zip(value, expected, strict=True):
        if (not isinstance(item, dict) or any(item.get(key) != original[key] for key in ("source", "bytes", "sha256"))
                or not isinstance(item.get("status"), str)
                or item["status"] not in allowed
                or not isinstance(item.get("parts"), list)):
            raise ExtractionError(INVALID)
    return tuple(value)


def destination(root, name):
    if root.is_symlink() or any(parent.is_symlink() for parent in root.parents):
        raise ExtractionError(INVALID)
    path = root
    for component in Path(name).parts[:-1]:
        path = path / component
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ExtractionError(INVALID)
        path.mkdir(mode=0o700, exist_ok=True)
    path = path / Path(name).name
    if path.exists() or path.is_symlink():
        raise ExtractionError(INVALID)
    return path


class ExtractionClient:
    def __init__(self, url, *, transport=None, busy_wait_seconds=60.0, busy_retry_interval=0.5):
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError("Set WIKI_EXTRACTION_URL to an HTTP(S) extraction service URL.")
        self.url = url.rstrip("/")
        self.transport = transport
        self.busy_wait_seconds = max(0.0, float(busy_wait_seconds))
        self.busy_retry_interval = max(0.01, float(busy_retry_interval))

    async def erase(self, client, identifier, pending, *, required):
        notified = False
        while True:
            try:
                response = await client.delete(self.url + "/v1/runs/" + identifier, timeout=5)
                if response.status_code == 200 and response.json() == {"erased": True}:
                    return
            except (httpx.HTTPError, ValueError):
                pass
            if not required:
                return
            if not notified:
                log.error(PENDING)
                if pending:
                    try:
                        pending()
                    except Exception:
                        log.exception("Could not record extraction cleanup status")
                notified = True
            await asyncio.sleep(.2)

    async def extract(self, request, *, pending=None):
        entries = initial_accounting(request)
        identifier = uuid.uuid4().hex
        attempted = False
        reserved = False
        erased = False
        upload_started = False
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=WALL_SECONDS, trust_env=False) as client:
                try:
                    deadline = time.monotonic() + self.busy_wait_seconds
                    delay = self.busy_retry_interval
                    while True:
                        attempted = True
                        response = await client.put(self.url + "/v1/runs/" + identifier, timeout=10)
                        if response.status_code == 429:
                            attempted = False
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise ExtractorBusyError(BUSY)
                            await asyncio.sleep(min(delay, remaining))
                            delay = min(delay * 2.0, 2.0)
                            continue
                        if response.status_code != 201 or response.json() != {"reserved": True}:
                            raise ExtractionError(UNAVAILABLE)
                        break
                    reserved = True

                    async def upload():
                        yield frame({"request": request_header(request),
                                     "sources": [{"bytes": entry["bytes"], "sha256": entry["sha256"]}
                                                 for entry in entries]})
                        for part in request.parts:
                            with (request.work / part).open("rb") as stream:
                                while chunk := stream.read(CHUNK):
                                    yield chunk

                    with tempfile.TemporaryDirectory(prefix=".extract-result-", dir=request.work) as temporary:
                        staging = Path(temporary)
                        upload_started = True
                        async with client.stream("POST", self.url + "/v1/extract/" + identifier,
                                                 content=upload()) as response:
                            if response.status_code != 200:
                                raise ExtractionError(STOPPED)
                            reader = Reader(response.aiter_bytes(chunk_size=CHUNK))
                            header = await reader.header()
                            failed = header.get("outcome") == "failed"
                            allow_unsupported = getattr(request, "allow_unsupported", False)
                            if failed:
                                if (set(header) != {"outcome", "error", "accounting"}
                                        or not isinstance(header["error"], str) or len(header["error"]) > 4000):
                                    raise ExtractionError(INVALID)
                                records = accounting(header["accounting"], entries, failed=True)
                                raw_texts, texts, files = [], [], []
                            else:
                                if set(header) != {"outcome", "texts", "files", "accounting"}:
                                    raise ExtractionError(INVALID)
                                if header["outcome"] != "extracted":
                                    raise ExtractionError(INVALID)
                                records = accounting(header["accounting"], entries, allow_unsupported=allow_unsupported)
                                raw_texts = header["texts"]
                                if not isinstance(raw_texts, list) or len(raw_texts) != len(request.parts):
                                    raise ExtractionError(INVALID)
                                texts = []
                                for item, record in zip(raw_texts, records, strict=True):
                                    if record["status"] == "unsupported":
                                        if item is not None:
                                            raise ExtractionError(INVALID)
                                    else:
                                        if not isinstance(item, dict) or set(item) != {"bytes", "sha256"}:
                                            raise ExtractionError(INVALID)
                                        texts.append(item)
                                metadata(texts, MAX_TEXT_BYTES, MAX_SOURCE_PARTS)
                                files = metadata(header["files"], MAX_DERIVED_BYTES, 2 * MAX_IMAGES + 1)
                                names = [item.get("path") for item in files]
                                if (any(not request_output(request, name) for name in names)
                                        or len(set(names)) != len(names)
                                        or any(set(item) != {"path", "bytes", "sha256"} for item in files)):
                                    raise ExtractionError(INVALID)
                            blobs = []
                            for number, info in enumerate([*texts, *files]):
                                path = staging / str(number)
                                with path.open("xb") as stream:
                                    await reader.copy(stream, info)
                                blobs.append(path)
                            if await reader.take(len(END)) != END:
                                raise ExtractionError(INVALID)
                            await reader.eof()
                            erased = True
                        if failed:
                            if len(records) == 1 and records[0]["status"] == "unsupported":
                                error = UnsupportedFormatError(header["error"])
                            elif request.kind == "clean" and header["error"] == NO_CLEAN_COPY:
                                error = NoCleanCopyError()
                            else:
                                error = ExtractionError(header["error"])
                            error.accounting = records or failed_accounting(entries, str(error))
                            raise error
                        try:
                            blob_iter = iter(blobs[:len(texts)])
                            values = tuple(
                                None if item is None else next(blob_iter).read_text(encoding="utf-8")
                                for item in raw_texts
                            )
                        except UnicodeError:
                            raise ExtractionError(INVALID) from None
                        if sum(len(value) for value in values if value is not None) > MAX_TEXT:
                            raise ExtractionError(INVALID)
                        targets = [destination(request.work, item["path"]) for item in files]
                        installed = []
                        try:
                            for source, target in zip(blobs[len(texts):], targets, strict=True):
                                os.link(source, target, follow_symlinks=False)
                                installed.append(target)
                        except OSError:
                            for target in installed:
                                target.unlink()
                            raise ExtractionError(INVALID) from None
                        return Extraction(values, records)
                finally:
                    if attempted and not erased:
                        await drain(asyncio.create_task(
                            self.erase(client, identifier, pending, required=upload_started)))
                        if asyncio.current_task().cancelling():
                            raise asyncio.CancelledError
        except ExtractionError as exc:
            if not getattr(exc, "accounting", ()):
                exc.accounting = failed_accounting(entries, str(exc))
            raise
        except (httpx.HTTPError, ValueError, OSError) as exc:
            error = ExtractionError(STOPPED if reserved else UNAVAILABLE)
            error.accounting = failed_accounting(entries, str(error))
            raise error from exc


@dataclass(frozen=True)
class ExtractorSettings:
    scratch: Path = Path("/scratch")
    input_limit: int = 32 * 1024 * 1024
    wall_seconds: float = WALL_SECONDS
    reservation_seconds: float = 60
    require_tmpfs: bool = True
    require_memory_limit: bool = True
    memory_events: Path = Path("/sys/fs/cgroup/memory.events")


def tmpfs(path):
    path = path.resolve()
    best = (0, "")
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, _, after = line.partition(" - ")
        mount = Path(before.split()[4].replace("\\040", " "))
        if path.is_relative_to(mount) and len(str(mount)) > best[0]:
            best = len(str(mount)), after.split()[0]
    return best[1] == "tmpfs"


def memory_kills(path):
    try:
        return int(dict(line.split() for line in path.read_text().splitlines())["oom_kill"])
    except (OSError, ValueError, KeyError):
        return None


def child_pids(parent):
    children = {}
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            fields = (path / "stat").read_text().rsplit(") ", 1)[1].split()
            children.setdefault(int(fields[1]), []).append((int(path.name), fields[0]))
        except (OSError, ValueError, IndexError):
            pass
    found = []
    pending = [parent]
    while pending:
        for pid, state in children.get(pending.pop(), ()):
            pending.append(pid)
            if state != "Z":
                found.append(pid)
    return found


async def kill_tree(owner, token, process=None):
    # The dedicated service is a subreaper. Escaped sessions and env-clearing
    # orphans are still its descendants after their original parent exits.
    if process:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    while pids := child_pids(os.getpid()):
        for pid in reversed(pids):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        await asyncio.sleep(.01)
    if process:
        await process.wait()
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG)[0] == 0:
                break
        except ChildProcessError:
            break


class Run:
    def __init__(self, identifier):
        self.identifier = identifier
        self.task = None
        self.uploaded = asyncio.Event()
        self.erased = asyncio.Event()
        self.queue = asyncio.Queue(maxsize=2)
        self.expiry = None


def child_environment(run, owner, identifier):
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(run),
            "TMPDIR": str(run / "tmp"), "TEMP": str(run / "tmp"), "TMP": str(run / "tmp"),
            "WIKI_OCR_LANGUAGES": os.environ.get("WIKI_OCR_LANGUAGES", "eng"),
            "WIKI_EXTRACTION_OWNER": owner, "WIKI_EXTRACTION_RUN": identifier,
            "PYTHONDONTWRITEBYTECODE": "1"}


async def run_child(root, owner, identifier, request, settings, disconnected):
    (root / "request.json").write_text(json.dumps(request_header(request)))
    (root / "tmp").mkdir()
    before = memory_kills(settings.memory_events)
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; "
        "from wiki_hub.extractor import child_main; child_main(Path(sys.argv[2]))",
        str(Path(__file__).resolve().parent.parent), str(root),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        env=child_environment(root, owner, identifier), start_new_session=True)
    try:
        while process.returncode is None:
            if await disconnected():
                raise ClientDisconnect
            await asyncio.sleep(.05)
    finally:
        await drain(asyncio.create_task(kill_tree(owner, identifier, process)))
    after = memory_kills(settings.memory_events)
    if before is not None and after is not None and after > before:
        raise ExtractionError(MEMORY)
    if process.returncode:
        raise ExtractionError(STOPPED)
    result = root / "result.json"
    if result.is_symlink() or result.stat().st_size > MAX_HEADER:
        raise ExtractionError(INVALID)
    try:
        value = json.loads(result.read_bytes())
    except (ValueError, UnicodeError):
        raise ExtractionError(INVALID) from None
    return value


def collect(root, request, result, expected):
    if not isinstance(result, dict):
        raise ExtractionError(INVALID)
    if result.get("outcome") == "failed":
        message = result.get("error")
        if not isinstance(message, str) or len(message) > 4000:
            raise ExtractionError(INVALID)
        records = accounting(result.get("accounting"), expected, failed=True)
        return {"outcome": "failed", "error": message, "accounting": records}, []
    if result.get("outcome") != "extracted":
        raise ExtractionError(INVALID)
    allow_unsupported = getattr(request, "allow_unsupported", False)
    records = accounting(result.get("accounting"), expected, allow_unsupported=allow_unsupported)
    paths = []
    text_info = []
    for number, record in enumerate(records):
        path = root / f"text-{number}"
        if record["status"] == "unsupported":
            if path.exists() or path.is_symlink():
                raise ExtractionError(INVALID)
            text_info.append(None)
        else:
            text_info.append(file_info(path))
            paths.append(path)
    metadata([item for item in text_info if item is not None], MAX_TEXT_BYTES, MAX_SOURCE_PARTS)
    files = []
    for path in sorted(request.work.rglob("*")):
        if path.is_symlink() or (not path.is_dir() and not stat.S_ISREG(path.stat().st_mode)):
            raise ExtractionError(INVALID)
        if path.is_dir():
            continue
        name = str(path.relative_to(request.work))
        if name in request.parts:
            continue
        if not request_output(request, name):
            raise ExtractionError(INVALID)
        files.append({"path": name, **file_info(path)})
        paths.append(path)
    metadata(files, MAX_DERIVED_BYTES, 2 * MAX_IMAGES + 1)
    return {"outcome": "extracted", "accounting": records, "texts": text_info, "files": files}, paths


def create_app(settings=None):
    settings = settings or ExtractorSettings(input_limit=int(os.environ.get("WIKI_UPLOAD_LIMIT", 32 * 1024 * 1024)))
    owner = hashlib.sha256(str(settings.scratch.resolve()).encode()).hexdigest()
    current = None
    runs = 0
    ready = False

    @asynccontextmanager
    async def lifespan(app):
        nonlocal ready
        if sys.platform != "linux" or (settings.require_tmpfs and not tmpfs(settings.scratch)):
            raise RuntimeError("The extraction service requires private volatile tmpfs scratch on Linux.")
        if settings.require_memory_limit:
            try:
                cap = (settings.memory_events.parent / "memory.max").read_text().strip()
                if cap == "max" or int(cap) <= 0:
                    raise ValueError
            except (OSError, ValueError):
                raise RuntimeError("The extraction service requires its own finite cgroup memory limit.") from None
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
            raise RuntimeError("The extraction service must own and reap its process tree.")
        settings.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        await kill_tree(owner, None)
        for path in settings.scratch.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        ready = True
        try:
            yield
        finally:
            ready = False
            if current is not None:
                await erase_run(current)

    async def erase_run(run):
        nonlocal current
        if run.erased.is_set():
            return
        if run.expiry:
            run.expiry.cancel()
        if run.task is None:
            if current is run:
                current = None
            run.erased.set()
        else:
            run.task.cancel()
            await drain(run.task)
            await drain(asyncio.create_task(cleanup(run, settings.scratch / run.identifier)))

    async def health(_request):
        return JSONResponse({"status": "healthy" if ready else "starting", "active_runs": int(current is not None),
                             "runs": runs, "capabilities": ["extraction-v1", "pages-v1"]},
                            status_code=200 if ready else 503)

    async def control(request):
        nonlocal current
        identifier = request.path_params["identifier"]
        if not ready or not re.fullmatch(r"[a-f0-9]{32}", identifier):
            return JSONResponse({"error": "Unavailable"}, status_code=503)
        if request.method == "DELETE":
            if current is not None and current.identifier == identifier:
                await erase_run(current)
            return JSONResponse({"erased": True})
        if current is not None:
            return JSONResponse({"error": "Busy"}, status_code=429)
        current = run = Run(identifier)

        async def expire():
            await asyncio.sleep(settings.reservation_seconds)
            if run.task is None:
                await erase_run(run)

        run.expiry = asyncio.create_task(expire())
        return JSONResponse({"reserved": True}, status_code=201)

    async def produce(run, incoming):
        nonlocal current
        root = settings.scratch / run.identifier
        expected = []
        try:
            try:
                root.mkdir(mode=0o700)
                work = root / "work"
                work.mkdir()
                async with asyncio.timeout(settings.wall_seconds):
                    reader = Reader(incoming.stream())
                    header = await reader.header()
                    if set(header) != {"request", "sources"}:
                        raise ExtractionError(INVALID)
                    request = parse_request(work, header["request"])
                    sources = metadata(header["sources"], settings.input_limit, MAX_SOURCE_PARTS,
                                       INPUT.format(settings.input_limit // (1024 * 1024)))
                    if (len(sources) != len(request.parts)
                            or any(set(item) != {"bytes", "sha256"} for item in sources)):
                        raise ExtractionError(INVALID)
                    for part, info in zip(request.parts, sources, strict=True):
                        path = destination(work, part)
                        with path.open("xb") as stream:
                            await reader.copy(stream, info)
                    await reader.eof()
                    expected = initial_accounting(request)
                    run.uploaded.set()
                    result = await run_child(root, owner, run.identifier, request, settings, incoming.is_disconnected)
                    header, paths = collect(root, request, result, expected)
            except (ContentError, ValueError, OSError, TimeoutError) as exc:
                reason = (TIME if isinstance(exc, TimeoutError) else
                          str(exc) if isinstance(exc, ExtractionError) else STOPPED)
                header = {"outcome": "failed", "error": reason,
                          "accounting": failed_accounting(expected, reason)}
                paths = []
                run.uploaded.set()
            async with asyncio.timeout(settings.wall_seconds):
                await run.queue.put(frame(header))
                for path in paths:
                    with path.open("rb") as stream:
                        path.unlink()
                        while chunk := stream.read(CHUNK):
                            await run.queue.put(chunk)
                await run.queue.join()
                await drain(asyncio.create_task(cleanup(run, root)))
                await run.queue.put(END)
                await run.queue.put(_DONE)
        except (ContentError, ValueError, OSError, TimeoutError, ClientDisconnect):
            pass
        finally:
            await drain(asyncio.create_task(cleanup(run, root)))
            run.uploaded.set()

    async def cleanup(run, root):
        nonlocal current
        if run.erased.is_set():
            return
        await kill_tree(owner, run.identifier)
        while root.exists():
            try:
                shutil.rmtree(root)
            except OSError:
                log.error(PENDING)
                await asyncio.sleep(.2)
        if current is run:
            current = None
        run.erased.set()
        run.uploaded.set()

    async def consume(run):
        try:
            while True:
                if not run.queue.empty():
                    chunk = run.queue.get_nowait()
                else:
                    if run.task.done():
                        break
                    item = asyncio.create_task(run.queue.get())
                    done, _ = await asyncio.wait((item, run.task), return_when=asyncio.FIRST_COMPLETED)
                    if item not in done:
                        item.cancel()
                        await asyncio.gather(item, return_exceptions=True)
                        continue
                    chunk = item.result()
                if chunk is _DONE:
                    run.queue.task_done()
                    break
                try:
                    yield chunk
                finally:
                    run.queue.task_done()
        finally:
            await erase_run(run)

    async def extract(request):
        nonlocal runs
        run = current
        if (not ready or run is None or run.identifier != request.path_params["identifier"]
                or run.task is not None):
            return JSONResponse({"error": "Reserve an unused run first"}, status_code=409)
        run.expiry.cancel()
        runs += 1
        run.task = asyncio.create_task(produce(run, request))
        try:
            await run.uploaded.wait()
        except BaseException:
            await erase_run(run)
            raise
        return StreamingResponse(consume(run), media_type="application/octet-stream")

    return Starlette(lifespan=lifespan, routes=[Route("/health", health),
                     Route("/v1/runs/{identifier}", control, methods=["PUT", "DELETE"]),
                     Route("/v1/extract/{identifier}", extract, methods=["POST"])])


def child_main(root):
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")
    request = parse_request(root / "work", json.loads((root / "request.json").read_text()))
    try:
        result = extract_bundle(request)
        for number, text in enumerate(result.texts):
            if text is not None:
                (root / f"text-{number}").write_text(text, encoding="utf-8")
        value = {"outcome": "extracted", "accounting": result.accounting}
    except ContentError as exc:
        value = {"outcome": "failed", "error": str(exc), "accounting": getattr(exc, "accounting", ())}
    (root / "result.json").write_bytes(json.dumps(value, ensure_ascii=True).encode())


def main():
    from .log_identity import configure_logging, uvicorn_log_config

    configure_logging()
    parser = argparse.ArgumentParser(description="Run memory-isolated source extraction.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8200)
    parser.add_argument("--child", type=Path)
    args = parser.parse_args()
    if args.child is not None:
        child_main(args.child)
    else:
        import uvicorn
        uvicorn.run(
            create_app(),
            host=args.host,
            port=args.port,
            access_log=False,
            log_config=uvicorn_log_config(),
            timeout_keep_alive=65,
        )


if __name__ == "__main__":
    main()
