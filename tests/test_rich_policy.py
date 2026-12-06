"""Rich retains authority over traceback disclosure, filtering and output routing."""

import importlib.util
import io
import logging
import sys

import pytest
from rich.console import Console
from rich.logging import RichHandler

from wiki_hub import log_identity as logs


@pytest.fixture
def isolated_logging(monkeypatch):
    primary = logging.getLogger("fastmcp.synthetic_policy")
    secondary = logging.getLogger("fastmcp.synthetic_other")
    registered = [
        logging.getLogger(),
        *(
            item
            for item in logging.Logger.manager.loggerDict.copy().values()
            if isinstance(item, logging.Logger)
        ),
    ]
    states = {
        logger: (logger.handlers[:], logger.level, logger.propagate, logger.disabled) for logger in registered
    }
    formatters = {handler: handler.formatter for logger in registered for handler in logger.handlers}
    fallback = logging.lastResort
    if fallback is not None:
        formatters[fallback] = fallback.formatter
    logging.getLogger().handlers = [logging.NullHandler()]
    for logger in (primary, secondary):
        logger.handlers, logger.propagate, logger.disabled = [], False, False
        logger.setLevel(logging.DEBUG)
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    yield primary, secondary
    for logger, (handlers, level, propagate, disabled) in states.items():
        logger.handlers, logger.propagate, logger.disabled = handlers, propagate, disabled
        logger.setLevel(level)
    for handler, formatter in formatters.items():
        handler.setFormatter(formatter)
    logging.lastResort = fallback


@pytest.mark.parametrize("fallback", [False])
@pytest.mark.parametrize("suppress", [False, True])
@pytest.mark.parametrize("rich_tracebacks", [False, True])
@pytest.mark.parametrize("with_formatter", [False, True])
def test_rich_traceback_rendering_survives_identity(
    tmp_path, isolated_logging, fallback, suppress, rich_tracebacks, with_formatter
):
    source = tmp_path / "synthetic_failure.py"
    source.write_text(
        "\n".join(
            [f"def frame_{index}():\n    return frame_{index + 1}()" for index in range(8)]
            + ["def frame_8():\n    raise ValueError('safe-error')  # private-source-sentinel"]
        )
        + "\n"
    )
    spec = importlib.util.spec_from_file_location("synthetic_failure", source)
    synthetic = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(synthetic)
    try:
        synthetic.frame_0()
    except ValueError:
        exc_info = sys.exc_info()
    logger, _ = isolated_logging
    stream = io.StringIO()
    console = Console(file=stream, width=160, color_system=None)
    original = RichHandler(
        console=console,
        show_time=False,
        show_level=False,
        show_path=False,
        rich_tracebacks=rich_tracebacks,
        tracebacks_suppress=[str(tmp_path)] if suppress else [],
        tracebacks_max_frames=3,
    )
    if with_formatter:
        original.setFormatter(logging.Formatter("safe:%(message)s"))

    def record():
        event = logging.LogRecord(logger.name, logging.ERROR, "", 0, "retained", (), exc_info)
        event.private_extra = "private-extra-sentinel"
        return event

    with console.capture() as captured:
        original.handle(record())
    expected = captured.get().rstrip("\n")
    assert "ValueError: safe-error" in expected
    if rich_tracebacks:
        assert "frame_4" not in expected
        assert ("private-source-sentinel" not in expected) is suppress
    if fallback:
        logging.lastResort = original
    else:
        logger.handlers = [original]
    logs.identify_handlers()
    logs.identify_handlers()
    logger.handle(record())
    lines = stream.getvalue().splitlines()
    assert all("service=" in line and "source_revision=" in line and "instance=" in line for line in lines)
    retained = "\n".join(line.split(" level=ERROR ", 1)[1] for line in lines)
    if rich_tracebacks:
        if suppress:
            assert "private-source-sentinel" not in stream.getvalue()
        assert "frame_4" not in stream.getvalue()
    assert retained == expected
    assert "private-extra-sentinel" not in stream.getvalue()


def test_rich_filters_shared_identity_quiet_and_dynamic_stream_survive(isolated_logging):
    logger, sibling = isolated_logging
    stream = io.StringIO()
    console = Console(file=stream, width=120)
    original = RichHandler(console=console, show_time=False, show_level=False, show_path=False)
    original.setLevel(logging.ERROR)
    filtered = []

    def keep(record):
        filtered.append(record.msg)
        return record.msg != "filtered"

    original.addFilter(keep)
    original.setFormatter(logging.Formatter("safe:%(message)s"))
    logger.handlers = [original]
    sibling.handlers = [original]
    logs.identify_handlers()
    adopted = logger.handlers[0]
    logs.identify_handlers()
    assert logger.handlers == sibling.handlers == [adopted]
    assert adopted.level == logging.ERROR and adopted.filters == [keep]
    logger.warning("below threshold")
    logger.error("filtered")
    console.quiet = True
    logger.error("quiet")
    assert not stream.getvalue()
    console.quiet = False
    logger.error("first")
    first = stream.getvalue()
    assert first.split(" level=ERROR ", 1)[1].strip() == "safe:first"
    replacement = io.StringIO()
    console.file = replacement
    sibling.error("second")
    assert stream.getvalue() == first
    assert replacement.getvalue().split(" level=ERROR ", 1)[1].strip() == "safe:second"
    assert filtered == ["filtered", "quiet", "first", "second"]


@pytest.mark.parametrize("failure", [OSError, RecursionError])
def test_rich_sink_failure_follows_logging_policy(isolated_logging, monkeypatch, failure):
    class BrokenStream(io.StringIO):
        def write(self, text):
            raise failure("synthetic sink failure")

    logger, _ = isolated_logging
    original = RichHandler(console=Console(file=BrokenStream()))
    callbacks = []
    native_handle_error = original.handleError

    def handle_error(record):
        callbacks.append(record)
        native_handle_error(record)

    monkeypatch.setattr(original, "handleError", handle_error)
    logger.handlers = [original]
    monkeypatch.setattr(logging, "raiseExceptions", False)
    event = logging.LogRecord(logger.name, logging.ERROR, "", 0, "retained", (), None)
    logger.handle(event)
    assert callbacks == [event]
    callbacks.clear()
    logs.identify_handlers()
    logger.handle(event)
    assert callbacks == [event]


def test_sdk_rich_shared_with_root_keeps_one_adapter_without_expanding_scope(isolated_logging, monkeypatch):
    logger, _ = isolated_logging
    stream = io.StringIO()
    original = RichHandler(
        console=Console(file=stream, width=100), show_time=False, show_level=False, show_path=False
    )
    root = logging.getLogger()
    root.handlers = logger.handlers = [original]
    unrelated = logging.getLogger("wiki_hub.synthetic_independent_rich")
    untouched = RichHandler(console=Console(file=io.StringIO()))
    monkeypatch.setattr(unrelated, "handlers", [untouched])
    fallback = logging.lastResort
    logs.identify_handlers()
    adopted = root.handlers[0]
    logs.identify_handlers()
    assert root.handlers == logger.handlers == [adopted]
    assert unrelated.handlers == [untouched] and logging.lastResort is fallback
    logger.error("retained")
    line = stream.getvalue()
    assert line.count("service=") == 1
    assert line.split(" level=ERROR ", 1)[1].strip() == "retained"



def test_custom_identity_formatter_redaction_is_not_unwrapped(isolated_logging):
    class RedactingIdentity(logs.IdentityFormatter):
        def format(self, record):
            return super().format(record).replace("private-message-sentinel", "[redacted]")

    logger, _ = isolated_logging
    stream = io.StringIO()
    original = RichHandler(
        console=Console(file=stream, width=200), show_time=False, show_level=False, show_path=False
    )
    original.setFormatter(RedactingIdentity())
    logger.handlers = [original]
    logs.identify_handlers()
    logs.identify_handlers()
    logger.error("private-message-sentinel")
    retained = stream.getvalue()
    assert "private-message-sentinel" not in retained
    assert "[redacted]" in retained and "source_revision=" in retained
