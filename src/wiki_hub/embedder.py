"""An optional internal service that turns short texts into vectors with a bundled local model.

It holds no credentials, stores nothing and needs no network access of its own. Wiki Hub
uses it to find pages whose meaning, but not wording, matches a question. Keep its port on a
private application network.
"""

import argparse
import asyncio
import base64
import json
import logging
import os
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

log = logging.getLogger(__name__)
DEFAULT_PORT = 8400
MODEL_DIR = "/opt/models/multilingual-e5-small"
# Names the model, its quantization and the input format: a change here re-embeds every page.
MODEL = "multilingual-e5-small-int8/1"
PREFIX = {"query": "query: ", "passage": "passage: "}
# Unrelated texts still score about 0.8 with this model; below the floor, similarity alone is no evidence.
FLOOR = 0.84
MAX_BODY = 1024 * 1024
MAX_TEXTS = 32
MAX_CHARS = 1200
MAX_TOKENS = 192


class Model:
    def __init__(self, directory, threads):
        import onnxruntime
        from tokenizers import Tokenizer

        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = threads
        # Do not keep the largest batch's memory for the life of the process.
        options.enable_cpu_mem_arena = False
        self.session = onnxruntime.InferenceSession(
            str(directory / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"])
        self.inputs = {item.name for item in self.session.get_inputs()}
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(MAX_TOKENS)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")

    def __call__(self, kind, texts):
        import numpy

        encoded = self.tokenizer.encode_batch([PREFIX[kind] + text[:MAX_CHARS] for text in texts])
        ids = numpy.array([item.ids for item in encoded], dtype=numpy.int64)
        mask = numpy.array([item.attention_mask for item in encoded], dtype=numpy.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.inputs:
            feed["token_type_ids"] = numpy.zeros_like(ids)
        hidden = self.session.run(None, feed)[0]
        pooled = (hidden * mask[..., None]).sum(axis=1) / mask.sum(axis=1)[:, None]
        # Direction is all that matters, so each vector keeps eight bits per value at its own scale.
        scaled = pooled * (127 / numpy.abs(pooled).max(axis=1, keepdims=True))
        return [row.tobytes() for row in numpy.rint(scaled).astype(numpy.int8)]


def parse(raw):
    data = json.loads(raw)
    kind, texts = data["kind"], data["texts"]
    if (set(data) != {"kind", "texts"} or kind not in PREFIX or not isinstance(texts, list)
            or not 1 <= len(texts) <= MAX_TEXTS or not all(isinstance(text, str) and text for text in texts)):
        raise ValueError
    return kind, texts


def create_app(model):
    # Page batches run one at a time, so a question never waits behind a backlog of pages.
    slots = {"query": asyncio.Semaphore(2), "passage": asyncio.Semaphore(1)}

    async def health(request):
        return JSONResponse({"status": "healthy", "model": MODEL})

    async def embed(request):
        raw = bytearray()
        async for part in request.stream():
            raw.extend(part)
            if len(raw) > MAX_BODY:
                return JSONResponse({"error": "too_large"}, status_code=413)
        try:
            kind, texts = parse(bytes(raw))
        except (ValueError, KeyError, TypeError, RecursionError):
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        async with slots[kind]:
            vectors = await asyncio.to_thread(model, kind, texts)
        return JSONResponse({"model": MODEL, "floor": FLOOR,
                             "vectors": [base64.b64encode(vector).decode("ascii") for vector in vectors]})

    return Starlette(routes=[Route("/health", health), Route("/v1/embed", embed, methods=["POST"])])


def main():
    import uvicorn

    from .log_identity import configure_logging, uvicorn_log_config

    configure_logging()
    parser = argparse.ArgumentParser(description="Run the local text-similarity service.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("WIKI_EMBEDDER_PORT") or DEFAULT_PORT))
    args = parser.parse_args()
    model = Model(Path(os.environ.get("WIKI_EMBEDDER_MODEL_DIR") or MODEL_DIR),
                  int(os.environ.get("WIKI_EMBEDDER_THREADS") or 4))
    uvicorn.run(create_app(model), host=args.host, port=args.port, access_log=False,
                log_config=uvicorn_log_config(), timeout_keep_alive=65)


if __name__ == "__main__":
    main()
