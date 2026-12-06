"""Add application identity without replacing existing log filtering or formatting."""

import logging
import os
from copy import deepcopy
from functools import partial
from typing import Any
from uuid import uuid4

from rich.logging import RichHandler
from uvicorn.config import LOGGING_CONFIG
from uvicorn.logging import AccessFormatter, DefaultFormatter

from .build_identity import IDENTITY

_INSTANCE = uuid4().hex


def _after_fork() -> None:
    global _INSTANCE
    _INSTANCE = uuid4().hex


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def instance():
    return _INSTANCE


def _identity_prefix(record):
    record.service = IDENTITY.service
    record.version = IDENTITY.version
    record.source_revision = IDENTITY.source_revision
    record.instance = instance()
    return (f"service={record.service} version={record.version} source_revision={record.source_revision} "
            f"instance={record.instance} level={record.levelname} ")


def _attribute(prefix, message):
    return "\n".join(prefix + line for line in message.splitlines()) or prefix


class IdentityFormatter(logging.Formatter):
    def __init__(self, formatter=None):
        super().__init__()
        self.original = formatter or logging.Formatter()

    def format(self, record):
        prefix = _identity_prefix(record)
        # Delegate first so existing formatter-level redaction remains effective.
        return _attribute(prefix, self.original.format(record))


def _native_console_dispatch(console: Any, render: Any, hook: Any) -> Any:
    """Scope render provenance to this thread without replacing print dispatch."""
    from contextlib import contextmanager
    from threading import local

    @contextmanager
    def dispatch() -> Any:
        key = "_build_identity_render_dispatch"
        with console._lock:
            state = vars(console).get(key)
            if state is None:
                missing = object()
                state = {
                    "local": local(),
                    "users": 0,
                    "render": console.render,
                    "saved_render": vars(console).get("render", missing),
                    "missing": missing,
                    "hooks": console._render_hooks,
                }

                def current() -> Any:
                    stack = getattr(state["local"], "stack", ())
                    return stack[-1] if stack else None

                def dispatch_render(*args: Any, **kwargs: Any) -> Any:
                    context = current()
                    if context is None:
                        yield from state["render"](*args, **kwargs)
                        return
                    stack = state["local"].stack
                    stack.append(None)
                    try:
                        yield from context[0](*args, **kwargs)
                    finally:
                        stack.pop()

                class DispatchHook:
                    def __init__(self, original: Any) -> None:
                        self.original = original

                    def process_renderables(self, renderables: list[Any]) -> list[Any]:
                        context = current()
                        target = self.original
                        if context is not None:
                            target = context[1](target)
                        return target.process_renderables(renderables)

                class DispatchHooks:
                    def __getattr__(self, name: str) -> Any:
                        return getattr(state["hooks"], name)

                    def __getitem__(self, index: Any) -> Any:
                        items = state["hooks"][index]
                        if current() is None:
                            return items
                        if isinstance(index, slice):
                            return [DispatchHook(item) for item in items]
                        return DispatchHook(items)

                    def __len__(self) -> int:
                        return len(state["hooks"])

                    def __iter__(self) -> Any:
                        return iter(self[:])

                state["dispatch_render"] = dispatch_render
                state["dispatch_hooks"] = DispatchHooks()
                console.render = dispatch_render
                console._render_hooks = state["dispatch_hooks"]
                vars(console)[key] = state
            state["users"] += 1
            stack = getattr(state["local"], "stack", None)
            if stack is None:
                stack = state["local"].stack = []
            stack.append((render, hook))
        try:
            yield
        finally:
            with console._lock:
                stack.pop()
                state["users"] -= 1
                if not state["users"]:
                    if console.render is state["dispatch_render"]:
                        if state["saved_render"] is state["missing"]:
                            del console.render
                        else:
                            console.render = state["saved_render"]
                    if console._render_hooks is state["dispatch_hooks"]:
                        console._render_hooks = state["hooks"]
                    del vars(console)[key]

    return dispatch()


class _RichSink(logging.Handler):
    """Attribute only the output retained by Rich's existing rendering policy."""

    def __init__(self, original):
        super().__init__(original.level)
        self.original = original
        self.filters = list(original.filters)
        formatter = original.formatter
        self.setFormatter(formatter.original if type(formatter) is IdentityFormatter else formatter)

    def setFormatter(self, formatter):
        super().setFormatter(formatter)
        self.original.setFormatter(formatter)

    def emit(self, record):
        prefix = _identity_prefix(record)
        original = self.original
        original.acquire()
        console = original.console

        class RecordConsole:
            def __getattr__(self, name):
                return getattr(console, name)

            def __setattr__(self, name, value):
                setattr(console, name, value)

            def __delattr__(self, name):
                delattr(console, name)

            def print(self, *objects, **kwargs):
                from rich.control import Control, ControlType
                from rich.live import Live
                from rich.live_render import LiveRender
                from rich.segment import Segment

                host_renderables = set()
                markers = {}

                class Hook:
                    def __init__(self, original_hook):
                        self.original_hook = original_hook

                    def process_renderables(self, renderables):
                        incoming = {id(item) for item in renderables}
                        result = self.original_hook.process_renderables(renderables)
                        if isinstance(self.original_hook, Live):
                            host_renderables.update(
                                id(item) for item in result
                                if id(item) not in incoming and isinstance(item, (Control, LiveRender))
                            )
                        return result

                def marker(owned):
                    # Fresh tuple identities survive native cropping without width.
                    token = tuple([(ControlType.BELL,)])
                    markers[id(token)] = (token, owned)
                    return Segment("", None, token)

                def render(renderable, options=None):
                    yield marker(id(renderable) not in host_renderables)
                    yield from console.render(renderable, options)
                    yield marker(True)

                with console:
                    # Isolate only this print's thread-local segments, leaving any
                    # preceding host output in its enclosing capture or buffer.
                    preceding = console._buffer[:]
                    console._buffer.clear()
                    try:
                        with _native_console_dispatch(console, render, Hook):
                            console.print(*objects, **kwargs)
                        raw = console._buffer[:]
                    finally:
                        console._buffer[:] = preceding
                    groups = []
                    owned = True
                    for segment in raw:
                        provenance = markers.get(id(segment.control))
                        if provenance is not None:
                            owned = provenance[1]
                        elif groups and groups[-1][0] == owned:
                            groups[-1][1].append(segment)
                        else:
                            groups.append((owned, [segment]))
                    for owned, segments in groups:
                        if not owned:
                            console._buffer.extend(segments)
                            continue
                        if not console._render_buffer(segments):
                            continue
                        line_start = True
                        for segment in segments:
                            if segment.control:
                                console._buffer.append(segment)
                                continue
                            for part in segment.text.splitlines(keepends=True):
                                if line_start:
                                    console._buffer.append(Segment(prefix))
                                console._buffer.append(Segment(part, segment.style))
                                line_start = part.endswith("\n")
                        if not line_start:
                            console._buffer.append(Segment.line())

        try:
            original.console = RecordConsole()
            original.emit(record)
        finally:
            original.console = console
            original.release()


def identify_handlers():
    loggers = [logging.getLogger(), *(logger for name, logger in logging.Logger.manager.loggerDict.copy().items()
                if isinstance(logger, logging.Logger) and name.split(".")[0] in {"wiki_hub", "fastmcp", "uvicorn"})]
    # A shared SDK sink must stay one handler even when also attached to root.
    replacements = {handler: _RichSink(handler) for logger in loggers
                    if logger.name.split(".")[0] == "fastmcp"
                    for handler in logger.handlers if isinstance(handler, RichHandler)}
    for logger in loggers:
        for index, existing in enumerate(logger.handlers):
            handler = replacements.get(existing, existing)
            logger.handlers[index] = handler
            if not isinstance(handler, _RichSink) and not isinstance(handler.formatter, IdentityFormatter):
                handler.setFormatter(IdentityFormatter(handler.formatter))


def configure_logging(level=None):
    logging.basicConfig(level=level)
    identify_handlers()


def _formatter(formatter_type, **kwargs):
    return IdentityFormatter(formatter_type(**kwargs))


def uvicorn_log_config():
    config = deepcopy(LOGGING_CONFIG)
    for name, formatter_type in (("default", DefaultFormatter), ("access", AccessFormatter)):
        config["formatters"][name]["()"] = partial(_formatter, formatter_type)
    return config
