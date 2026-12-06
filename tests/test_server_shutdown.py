"""Verify wiki_hub.server.main configures bounded graceful shutdown."""
from __future__ import annotations

import uvicorn

from wiki_hub import server


def test_server_main_sets_bounded_graceful_shutdown(monkeypatch):
    captured = {}

    def fake_run(app, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(server, "configure_logging", lambda **kw: None)
    monkeypatch.setattr(server, "create_app", lambda: object())
    monkeypatch.setattr(server, "uvicorn_log_config", lambda: None)
    monkeypatch.setattr(uvicorn, "run", fake_run)

    server.main()
    assert captured["timeout_keep_alive"] == 65
    assert captured["timeout_graceful_shutdown"] == 5
