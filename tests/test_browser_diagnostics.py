"""Unit and Playwright canary tests for redacted browser failure diagnostics."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from browser_diagnostics import (
    BrowserDiagnosticsRecorder,
    full_trace_enabled,
    redact_text,
    redact_url,
)


def test_redact_url_strips_query_fragment_and_userinfo() -> None:
    raw = "https://alice:s3cr3t@wiki.example.com:8443/wikis/notes?token=abc&code=123#access_token=xyz"
    assert redact_url(raw) == "https://wiki.example.com:8443/wikis/notes"
    assert redact_url("data:text/html;base64,c2VjcmV0") == "data:<redacted>"
    assert redact_url("about:blank") == "about:blank"


def test_redact_text_strips_bearer_cookies_tokens_and_urls() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvd25lciJ9.signature123456"
    sample = "\n".join(
        [
            "Failed request https://user:pw@wiki.example.com/api?access_token=tok1#frag",
            "Auth failed with Bearer top-secret-bearer",
            "Authorization: Basic dXNlcjpwYXNz",
            "Cookie: session=cookie-secret-val",
            f"jwt={jwt} api_key=mykey123",
        ]
    )
    redacted = redact_text(sample)
    for leaked in (
        "user:pw",
        "tok1",
        "frag",
        "top-secret-bearer",
        "dXNlcjpwYXNz",
        "cookie-secret-val",
        jwt,
        "mykey123",
    ):
        assert leaked not in redacted
    assert "https://wiki.example.com/api" in redacted
    assert "Bearer [REDACTED]" in redacted
    assert "Authorization: [REDACTED]" in redacted
    assert "Cookie: [REDACTED]" in redacted
    assert "[REDACTED_JWT]" in redacted
    assert "api_key=[REDACTED]" in redacted


def test_full_trace_blocked_on_fleet_jenkins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLEET_JENKINS", raising=False)
    monkeypatch.delenv("WIKI_BROWSER_FULL_TRACE", raising=False)
    assert full_trace_enabled() is False

    monkeypatch.setenv("WIKI_BROWSER_FULL_TRACE", "1")
    assert full_trace_enabled() is True

    monkeypatch.setenv("FLEET_JENKINS", "true")
    assert full_trace_enabled() is False

    monkeypatch.setenv("FLEET_JENKINS", "TRUE")
    assert full_trace_enabled() is False


def test_recorder_writes_redacted_diagnostics_without_full_trace_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WIKI_BROWSER_FULL_TRACE", raising=False)
    monkeypatch.delenv("FLEET_JENKINS", raising=False)
    recorder = BrowserDiagnosticsRecorder("tests/test_sample.py::test_example")
    recorder.console_errors.append(redact_text("Bearer secret123"))
    recorder.page_errors.append(redact_text("Error at https://u:p@host.example.com/p?token=t"))
    recorder.failed_requests.append(
        {"method": "GET", "url": redact_url("https://host.example.com/api?k=v"), "status": 500}
    )

    out_dir = recorder.flush(tmp_path / "diag")
    data = json.loads((out_dir / "diagnostics.json").read_text(encoding="utf-8"))
    assert data["test"] == "tests/test_sample.py::test_example"
    assert data["console_errors"] == ["Bearer [REDACTED]"]
    assert data["page_errors"] == ["Error at https://host.example.com/p"]
    assert data["failed_requests"] == [{"method": "GET", "url": "https://host.example.com/api", "status": 500}]
    assert not (out_dir / "trace.zip").exists()
    assert not (out_dir / "dom.html").exists()


class _CanaryHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        if self.path.startswith("/canary"):
            body = (
                b"<!doctype html><html><body><h1>Canary</h1><script>"
                b'console.error("Canary console err: Bearer secret-bearer-999 Cookie: sid=cookie-leak");'
                b'fetch("/api/fail?token=query-secret").then(() => {'
                b"  window.__canary_fetch_done = true;"
                b"});"
                b'setTimeout(() => { throw new Error("Canary boom https://bob:pw@example.com/x?api_key=k42"); }, 20);'
                b"</script></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/api/fail"):
            body = b"RAW_RESPONSE_BODY_SECRET_DO_NOT_LEAK"
            self.send_response(500)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Set-Cookie", "session=response-cookie-leak")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


@pytest.mark.skipif(
    not os.environ.get("WIKI_TEST_BROWSER"),
    reason="Run make check-browser to enable Chromium",
)
def test_playwright_listener_canary_captures_redacted_diagnostics_and_screenshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from playwright.sync_api import sync_playwright

    diag_root = tmp_path / "browser-failures"
    monkeypatch.setenv("WIKI_BROWSER_DIAGNOSTICS_DIR", str(diag_root))
    monkeypatch.delenv("WIKI_BROWSER_FULL_TRACE", raising=False)
    monkeypatch.delenv("FLEET_JENKINS", raising=False)

    server = HTTPServer(("127.0.0.1", 0), _CanaryHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        recorder = BrowserDiagnosticsRecorder("tests/test_browser_diagnostics.py::canary")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context()
            recorder.attach_context(context)
            page = context.new_page()
            recorder.attach_page(page)
            page.goto(f"http://127.0.0.1:{port}/canary?token=url-secret#access_token=frag-secret")
            page.wait_for_function("() => window.__canary_fetch_done === true", timeout=5000)
            page.wait_for_timeout(100)
            out_dir = recorder.flush()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert out_dir.parent == diag_root
    diag_file = out_dir / "diagnostics.json"
    screenshot = out_dir / "failure.png"
    assert diag_file.is_file()
    assert screenshot.is_file()
    assert screenshot.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert not (out_dir / "trace.zip").exists()
    assert not (out_dir / "dom.html").exists()

    raw_text = diag_file.read_text(encoding="utf-8")
    for secret in (
        "url-secret",
        "frag-secret",
        "secret-bearer-999",
        "cookie-leak",
        "query-secret",
        "bob:pw",
        "k42",
        "RAW_RESPONSE_BODY_SECRET_DO_NOT_LEAK",
        "response-cookie-leak",
    ):
        assert secret not in raw_text, f"Secret leaked in diagnostics.json: {secret}"

    data = json.loads(raw_text)
    assert data["url"] == f"http://127.0.0.1:{port}/canary"
    assert any("Canary console err" in msg and "Bearer [REDACTED]" in msg for msg in data["console_errors"])
    assert any("Canary boom" in msg and "https://example.com/x" in msg for msg in data["page_errors"])
    assert any(
        req["method"] == "GET" and req["url"] == f"http://127.0.0.1:{port}/api/fail" and req["status"] == 500
        for req in data["failed_requests"]
    )
