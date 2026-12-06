import logging
import sys

from wiki_hub import extractor


def test_extractor_server_retains_native_records_with_product_identity(monkeypatch, capsys):
    import uvicorn

    monkeypatch.setattr(sys, "argv", ["extractor"])
    monkeypatch.setattr(extractor, "create_app", lambda: object())
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])

    def serve(app, **options):
        assert options["access_log"] is False
        logging.getLogger("wiki_hub.extractor").warning("synthetic extraction warning")
        assert options["log_config"]["formatters"]["default"]["()"]

    monkeypatch.setattr(uvicorn, "run", serve)
    extractor.main()
    output = capsys.readouterr().err
    assert "service=wiki-hub" in output and "source_revision=" in output
    assert "synthetic extraction warning" in output
