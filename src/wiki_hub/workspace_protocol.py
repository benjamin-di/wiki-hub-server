"""Frozen hosted protocol validation and authenticated, bounded Unix transport."""

import asyncio
import hashlib
import json
import math
import os
import socket
import stat
import struct
from functools import lru_cache
from importlib.resources import files

from jsonschema import Draft202012Validator, FormatChecker, validators

from .gitstore import ContentError

CONTRACT_SOURCE = "fec1a5f61661955868cf122de0ebf34f34696230"
CONTRACT_TREE = "f1c7182c7abdb0a1959bd8cf9ee24feaceba1412"
CONTRACT_REVISION = 5
FIXTURES_SHA256 = "1b436671702cbff92a8a5782391201c61902c5cbfdd7dd2a6c521436b28083a1"
BODY_LIMIT = 512 * 1024
HEADER_LIMIT = 8192
PROMPT_LIMIT = 65536
EVENT_LIMIT = 16384
BATCH_LIMIT = 256 * 1024
CONTROL_SECONDS = 10


class ControlError(ContentError):
    def __init__(self, code="unavailable", status=503, retryable=False):
        self.code, self.status, self.retryable = code, status, retryable
        super().__init__("Conversation control: " + code.replace("_", " ") + ".")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field.")
        result[key] = value
    return result


def _constant(_value):
    raise ValueError("Non-finite JSON number.")


def _float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Non-finite JSON number.")
    return result


def decode(data):
    if len(data) > BODY_LIMIT:
        raise ValueError("JSON body exceeds the control bound.")
    try:
        return json.loads(data.decode("utf-8", errors="strict"), object_pairs_hook=_pairs,
                          parse_constant=_constant, parse_float=_float)
    except RecursionError:
        raise ValueError("JSON nesting exceeds the control bound.") from None


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


_types = Draft202012Validator.TYPE_CHECKER.redefine(
    "integer", lambda _checker, value: type(value) is int).redefine(
    "number", lambda _checker, value: type(value) is int or (type(value) is float and math.isfinite(value)))
_Validator = validators.extend(Draft202012Validator, type_checker=_types)
_SCHEMAS = json.loads(files("wiki_hub.hosted_protocol").joinpath("schemas.json").read_text())


@lru_cache
def validator(kind):
    return _Validator({"$ref": "#/$defs/" + kind, "$defs": _SCHEMAS["$defs"]}, format_checker=FormatChecker())


def valid(kind, value):
    try:
        return validator(kind).is_valid(value)
    except (ValueError, TypeError, RecursionError):
        return False


def read_document(path, *, trusted=False, digest=None):
    """Read one bounded regular file without following a final symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (trusted and (info.st_uid != 0 or info.st_mode & 0o027)):
                return None
            data = stream.read(BODY_LIMIT + 1)
            if digest is not None and hashlib.sha256(data).hexdigest() != digest:
                return None
            value = decode(data)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def check_result(request, response, status):
    kind = "control_result" if status == 200 else "control_error"
    if not valid(kind, response):
        raise ControlError()
    for key in ("request_id", "operation", "runtime", "session", "epoch", "generation"):
        if response[key] != request[key]:
            raise ControlError()
    if status != 200:
        statuses = {"malformed": 400, "unsupported_schema": 400, "bounds": 400,
                    "authority_denied": 403, "admission_denied": 403, "not_found": 404,
                    "stale_authority": 409, "conflict": 409, "cursor_invalid": 409, "busy": 409,
                    "rate_limited": 429, "unavailable": 503, "store_full": 503, "recovery_pending": 503}
        code = response["code"]
        if statuses[code] != status or response["retryable"] != (code in {
                "busy", "rate_limited", "unavailable", "store_full", "recovery_pending"}):
            raise ControlError()
        raise ControlError(code, status, response["retryable"])
    result = response["result"]
    operation = request["operation"]
    if operation in ("open", "status") and result["context_epoch"] > request["epoch"]:
        raise ControlError()
    if operation in ("status", "submit") and result["conversation"] != request["conversation"]:
        raise ControlError()
    turns = []
    if operation == "submit":
        turns.append(result)
    elif operation in ("open", "status") and result["active_turn"]:
        if result["active_turn"]["conversation"] != result["conversation"]:
            raise ControlError()
        turns.append(result["active_turn"])
    elif operation == "events":
        events, after = result["events"], request["after"]
        if len(encode(events)) > BATCH_LIMIT:
            raise ControlError()
        for index, event in enumerate(events, after + 1):
            if (event["conversation"] != request["conversation"] or event["sequence"] != index
                    or len(encode(event)) > EVENT_LIMIT
                    or (event["type"] == "text" and len(event["payload"]["text"].encode("utf-8")) > 8192)):
                raise ControlError()
            turns.append(event)
        if result["next"] != after + len(events) or (result["has_more"] and not events):
            raise ControlError()
    for turn in turns:
        acceptance = turn["acceptance"]
        origin = acceptance["origin"]
        if (origin["runtime"] != request["runtime"] or origin["session"] != request["session"]
                or origin["epoch"] > request["epoch"]
                or (origin["epoch"] == request["epoch"] and origin["generation"] > request["generation"])
                or acceptance["deadline_at"] != acceptance["accepted_at"] + 900):
            raise ControlError()
        if operation == "submit" and origin["epoch"] != request["epoch"]:
            raise ControlError()
        if operation in ("open", "status") and origin["epoch"] != result["context_epoch"]:
            raise ControlError()
    return result


class BrokerClient:
    def __init__(self, path, *, peer_uid=1502):
        self.path, self.peer_uid = str(path), peer_uid

    async def call(self, request):
        if not valid("control_request", request):
            raise ControlError("malformed", 400)
        try:
            payload = encode(request)
            if len(payload) > BODY_LIMIT or (request["operation"] == "submit"
                    and len(request["prompt"].encode("utf-8")) > PROMPT_LIMIT):
                raise ControlError("bounds", 400)
            async with asyncio.timeout(CONTROL_SECONDS):
                return await self._call(request, payload)
        except ControlError:
            raise
        except (OSError, TimeoutError, ValueError, UnicodeError, RecursionError,
                asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            # A missing reply never proves that a submission was not accepted.
            raise ControlError() from None

    async def _call(self, request, payload):
        reader, writer = await asyncio.open_unix_connection(self.path, limit=HEADER_LIMIT)
        try:
            peer = writer.get_extra_info("socket")
            if not hasattr(socket, "SO_PEERCRED") or peer is None:
                raise ControlError()
            _pid, uid, _gid = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != self.peer_uid:
                raise ControlError()
            writer.write(("POST /control HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
                          "Content-Type: application/json\r\nContent-Length: " + str(len(payload))
                          + "\r\n\r\n").encode("ascii") + payload)
            await writer.drain()
            header = await reader.readuntil(b"\r\n\r\n")
            if len(header) > HEADER_LIMIT:
                raise ControlError()
            lines = header[:-4].decode("ascii").split("\r\n")
            status_line = lines.pop(0).split(" ", 2)
            if len(status_line) != 3 or status_line[0] != "HTTP/1.1" or not status_line[1].isdigit():
                raise ControlError()
            status, headers = int(status_line[1]), {}
            for line in lines:
                key, separator, value = line.partition(":")
                if (not separator or not key or key != key.strip() or key.lower() in headers
                        or any(c.isspace() for c in key)):
                    raise ControlError()
                headers[key.lower()] = value.strip()
            length = headers.get("content-length", "")
            if (not length.isascii() or not length.isdecimal() or int(length) > BODY_LIMIT
                    or headers.get("connection", "").lower() != "close"
                    or any(key in headers for key in ("transfer-encoding", "content-encoding", "expect"))):
                raise ControlError()
            body = await reader.readexactly(int(length))
            if await reader.read(1) or headers.get("content-type") != "application/json":
                raise ControlError()
            return check_result(request, decode(body), status)
        finally:
            writer.transport.abort()
