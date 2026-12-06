"""Redacted-by-default Playwright browser failure diagnostics."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

MAX_EVENTS = 200
MAX_TEXT_LEN = 2000

_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"<>]+", re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_HEADER_SECRET_RE = re.compile(
    r"\b(Authorization|Proxy-Authorization|Cookie|Set-Cookie)\s*:\s*[^\r\n;,]+",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"\b(access_token|id_token|refresh_token|api_key|apikey|token|secret|password|passwd|session|sid|cookie)"
    r"\s*([=:])\s*(?!\[REDACTED\])([^\s&;,\"'<>]+)",
    re.IGNORECASE,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b")


def full_trace_enabled() -> bool:
    """Allow full trace/DOM dumps only on local opt-in, never on Jenkins."""
    if os.environ.get("FLEET_JENKINS", "").lower() == "true":
        return False
    return os.environ.get("WIKI_BROWSER_FULL_TRACE") == "1"


def diagnostics_dir() -> Path:
    configured = os.environ.get("WIKI_BROWSER_DIAGNOSTICS_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path(".artifacts/browser-failures")


def sanitize_nodeid(nodeid: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", nodeid).strip("_")
    digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:10]
    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip("_")
    return f"{cleaned or 'test'}-{digest}"


def redact_url(url: str) -> str:
    """Strip userinfo, query strings, and fragments from a URL."""
    if not url:
        return ""
    lowered = url.lower()
    if lowered.startswith("data:"):
        return "data:<redacted>"
    parts = urlsplit(url)
    if not parts.scheme and not parts.netloc:
        return parts.path
    hostname = parts.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{hostname}:{port}" if port is not None else hostname
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def redact_text(text: str) -> str:
    """Redact URLs, auth tokens, cookies, and secret-like key/value pairs."""
    if not text:
        return ""
    redacted = _URL_RE.sub(lambda match: redact_url(match.group(0)), text)
    redacted = _JWT_RE.sub("[REDACTED_JWT]", redacted)
    redacted = _AUTH_SCHEME_RE.sub(lambda match: f"{match.group(1)} [REDACTED]", redacted)
    redacted = _HEADER_SECRET_RE.sub(lambda match: f"{match.group(1)}: [REDACTED]", redacted)
    redacted = _KV_SECRET_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]", redacted)
    if len(redacted) > MAX_TEXT_LEN:
        redacted = redacted[:MAX_TEXT_LEN] + "...[truncated]"
    return redacted


class BrowserDiagnosticsRecorder:
    """Collects redacted browser events and writes failure diagnostics on demand."""

    def __init__(self, test_name: str, *, base_dir: Path | None = None) -> None:
        self.test_name = test_name
        self.base_dir = base_dir
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self.failed_requests: list[dict[str, Any]] = []
        self._pages: list[Any] = []
        self._contexts: list[Any] = []
        self._attached_pages: set[int] = set()
        self._attached_contexts: set[int] = set()
        self._tracing_contexts: set[int] = set()
        self._flushed = False

    @property
    def flushed(self) -> bool:
        return self._flushed

    @property
    def has_activity(self) -> bool:
        return bool(
            self._pages
            or self._contexts
            or self.console_errors
            or self.page_errors
            or self.failed_requests
        )

    def attach_context(self, context: Any) -> None:
        ctx_id = id(context)
        if ctx_id in self._attached_contexts:
            return
        self._attached_contexts.add(ctx_id)
        self._contexts.append(context)
        if full_trace_enabled():
            with contextlib.suppress(Exception):
                context.tracing.start(screenshots=True, snapshots=True, sources=False)
                self._tracing_contexts.add(ctx_id)

    def attach_page(self, page: Any) -> None:
        page_id = id(page)
        if page_id in self._attached_pages:
            return
        self._attached_pages.add(page_id)
        self._pages.append(page)
        with contextlib.suppress(Exception):
            ctx = getattr(page, "context", None)
            if ctx is not None:
                self.attach_context(ctx)

        def on_console(message: Any) -> None:
            if len(self.console_errors) >= MAX_EVENTS:
                return
            with contextlib.suppress(Exception):
                if getattr(message, "type", None) == "error":
                    self.console_errors.append(redact_text(str(message.text)))

        def on_pageerror(error: Any) -> None:
            if len(self.page_errors) >= MAX_EVENTS:
                return
            with contextlib.suppress(Exception):
                stack = getattr(error, "stack", None)
                text = str(stack) if stack else str(error)
                self.page_errors.append(redact_text(text))

        def on_response(response: Any) -> None:
            if len(self.failed_requests) >= MAX_EVENTS:
                return
            with contextlib.suppress(Exception):
                status = int(response.status)
                if status >= 400:
                    req = response.request
                    self.failed_requests.append(
                        {
                            "method": str(req.method),
                            "url": redact_url(str(req.url)),
                            "status": status,
                        }
                    )

        def on_requestfailed(request: Any) -> None:
            if len(self.failed_requests) >= MAX_EVENTS:
                return
            with contextlib.suppress(Exception):
                entry: dict[str, Any] = {
                    "method": str(request.method),
                    "url": redact_url(str(request.url)),
                    "status": None,
                }
                failure = getattr(request, "failure", None)
                if failure:
                    entry["failure"] = redact_text(str(failure))
                self.failed_requests.append(entry)

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)
        page.on("requestfailed", on_requestfailed)

    def _active_page(self) -> Any | None:
        for page in reversed(self._pages):
            with contextlib.suppress(Exception):
                if not page.is_closed():
                    return page
        return None

    def flush(self, output_dir: Path | None = None) -> Path:
        self._flushed = True
        root = output_dir if output_dir is not None else (self.base_dir or diagnostics_dir()) / sanitize_nodeid(
            self.test_name
        )
        root.mkdir(parents=True, exist_ok=True)

        page = self._active_page()
        current_url = ""
        if page is not None:
            with contextlib.suppress(Exception):
                current_url = redact_url(str(page.url))

        payload = {
            "test": self.test_name,
            "url": current_url,
            "console_errors": list(self.console_errors),
            "page_errors": list(self.page_errors),
            "failed_requests": list(self.failed_requests),
        }
        (root / "diagnostics.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        if page is not None:
            with contextlib.suppress(Exception):
                page.screenshot(path=str(root / "failure.png"), full_page=True)

        if full_trace_enabled():
            if page is not None:
                with contextlib.suppress(Exception):
                    (root / "dom.html").write_text(page.content(), encoding="utf-8")
            for ctx in reversed(self._contexts):
                if id(ctx) in self._tracing_contexts:
                    self._tracing_contexts.discard(id(ctx))
                    with contextlib.suppress(Exception):
                        ctx.tracing.stop(path=str(root / "trace.zip"))
                        break
        return root

    def stop_traces_without_saving(self) -> None:
        for ctx in list(self._contexts):
            if id(ctx) in self._tracing_contexts:
                self._tracing_contexts.discard(id(ctx))
                with contextlib.suppress(Exception):
                    ctx.tracing.stop()


def _is_skip_exception(exc_type: type[BaseException] | None) -> bool:
    if exc_type is None:
        return False
    return exc_type.__name__ in {"Skipped", "XFailed"}


@contextlib.contextmanager
def install_playwright_hooks(recorder: BrowserDiagnosticsRecorder) -> Iterator[BrowserDiagnosticsRecorder]:
    """Patch Playwright sync_api for the active test so failures flush before teardown."""
    try:
        from playwright.sync_api import Browser, BrowserContext
        from playwright.sync_api._context_manager import PlaywrightContextManager
    except ImportError:
        yield recorder
        return

    orig_browser_new_context = Browser.new_context
    orig_browser_new_page = Browser.new_page
    orig_context_new_page = BrowserContext.new_page
    orig_browser_close = Browser.close
    orig_cm_exit = PlaywrightContextManager.__exit__

    def wrapped_browser_new_context(self: Any, *args: Any, **kwargs: Any) -> Any:
        context = orig_browser_new_context(self, *args, **kwargs)
        recorder.attach_context(context)
        return context

    def wrapped_browser_new_page(self: Any, *args: Any, **kwargs: Any) -> Any:
        page = orig_browser_new_page(self, *args, **kwargs)
        recorder.attach_page(page)
        return page

    def wrapped_context_new_page(self: Any, *args: Any, **kwargs: Any) -> Any:
        page = orig_context_new_page(self, *args, **kwargs)
        recorder.attach_page(page)
        return page

    def wrapped_browser_close(self: Any, *args: Any, **kwargs: Any) -> Any:
        exc_type = sys.exc_info()[0]
        if exc_type is not None and not _is_skip_exception(exc_type) and not recorder.flushed and recorder.has_activity:
            with contextlib.suppress(Exception):
                recorder.flush()
        elif not recorder.flushed:
            recorder.stop_traces_without_saving()
        return orig_browser_close(self, *args, **kwargs)

    def wrapped_cm_exit(self: Any, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        if exc_type is not None and not _is_skip_exception(exc_type) and not recorder.flushed and recorder.has_activity:
            with contextlib.suppress(Exception):
                recorder.flush()
        elif not recorder.flushed:
            recorder.stop_traces_without_saving()
        return orig_cm_exit(self, exc_type, exc_val, exc_tb)

    Browser.new_context = wrapped_browser_new_context  # type: ignore[method-assign]
    Browser.new_page = wrapped_browser_new_page  # type: ignore[method-assign]
    BrowserContext.new_page = wrapped_context_new_page  # type: ignore[method-assign]
    Browser.close = wrapped_browser_close  # type: ignore[method-assign]
    PlaywrightContextManager.__exit__ = wrapped_cm_exit  # type: ignore[method-assign]
    try:
        yield recorder
    finally:
        Browser.new_context = orig_browser_new_context  # type: ignore[method-assign]
        Browser.new_page = orig_browser_new_page  # type: ignore[method-assign]
        BrowserContext.new_page = orig_context_new_page  # type: ignore[method-assign]
        Browser.close = orig_browser_close  # type: ignore[method-assign]
        PlaywrightContextManager.__exit__ = orig_cm_exit  # type: ignore[method-assign]
