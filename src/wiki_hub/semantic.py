"""Client for the optional `wiki-embedder` service. Without it, search matches words only."""

import asyncio
import base64
import json
import logging
import math
import time
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)
BATCH = 16
QUERY_SECONDS = 2
PASSAGE_SECONDS = 120
# After a failure, questions skip the service for a while instead of each waiting for it.
COOLDOWN = 30
MAX_RESPONSE = 1024 * 1024


@dataclass(frozen=True)
class Embedding:
    model: str
    floor: float
    vectors: tuple[bytes, ...]


def parse(payload, count):
    model, floor, vectors = payload["model"], payload["floor"], payload["vectors"]
    if (not isinstance(model, str) or not 1 <= len(model) <= 200 or not model.isascii() or not isinstance(floor, float)
            or not math.isfinite(floor)):
        raise ValueError("invalid model")
    decoded = tuple(base64.b64decode(vector, validate=True) for vector in vectors)
    if len(decoded) != count or not 16 <= len(decoded[0]) <= 8192 or len({len(v) for v in decoded}) != 1:
        raise ValueError("invalid vectors")
    return Embedding(model, floor, decoded)


class EmbedderClient:
    def __init__(self, url, *, transport=None):
        self.url = url.rstrip("/")
        self.transport = transport
        self.model = None
        self.retry_at = 0.0

    async def embed(self, kind, texts):
        """Vectors for each text, or None while the service is unavailable. Never raises for the service."""
        if time.monotonic() < self.retry_at:
            return None
        timeout = QUERY_SECONDS if kind == "query" else PASSAGE_SECONDS
        try:
            # One deadline for the whole exchange: a client timeout restarts with every chunk received.
            async with asyncio.timeout(timeout), httpx.AsyncClient(
                    timeout=timeout, trust_env=False, transport=self.transport) as client, client.stream(
                    "POST", self.url + "/v1/embed", json={"kind": kind, "texts": texts}) as response:
                response.raise_for_status()
                raw = bytearray()
                async for part in response.aiter_bytes():
                    raw.extend(part)
                    if len(raw) > MAX_RESPONSE:
                        raise ValueError("oversized response")
            result = parse(json.loads(raw), len(texts))
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, KeyError, TypeError, IndexError,
                RecursionError) as error:
            log.warning("Similarity search is unavailable (%s); matching words only", type(error).__name__)
            self.retry_at = time.monotonic() + COOLDOWN
            return None
        self.model = result.model
        return result
