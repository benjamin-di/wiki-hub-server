#!/usr/bin/env bash
# Smoke the exact candidate without network access or persistent application state.
set -euo pipefail
image="${1:?image required}"
revision="${2:?expected source revision required}"
version="${3:?expected application version required}"
docker run --rm -i --network none --read-only --memory 768m \
  --tmpfs /data:uid=1001 --tmpfs /tmp:size=512m,uid=1001 \
  --entrypoint python "$image" - "$revision" "$version" <<'PY'
import json
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

import pillow_heif
from PIL import Image, ImageDraw, ImageFont

from wiki_hub.extraction import extract_text
from wiki_hub.server import create_app
from wiki_hub.build_identity import IDENTITY, normalize_version

assert IDENTITY.source_revision == sys.argv[1].lower(), "Application source revision differs"
assert IDENTITY.version == normalize_version(sys.argv[2]), "Application version differs"
assert IDENTITY.source_revision != "unknown", "Image lacks application build metadata"
print(json.dumps(asdict(IDENTITY), sort_keys=True))

with tempfile.TemporaryDirectory() as directory:
    source = Path(directory) / "receipt.heic"
    image = Image.new("RGB", (640, 160), "white")
    ImageDraw.Draw(image).text((20, 45), "SYNTHETIC RECEIPT 12345", fill="black",
                              font=ImageFont.load_default(size=36))
    pillow_heif.from_pillow(image).save(source, quality=95)
    assert "SYNTHETIC RECEIPT 12345" in extract_text(source), "HEIF decode/OCR failed"
print("HEIF decode/OCR passed", pillow_heif.libheif_info()["libheif"])
PY
# The bundled model must load and tell topics apart across languages, as the user the service runs as.
docker run --rm -i --network none --read-only --memory 768m --cap-drop ALL \
  --entrypoint python "$image" - <<'PY'
import os
from pathlib import Path

import numpy

from wiki_hub.embedder import MODEL_DIR, Model

assert os.getuid() != 0 and os.environ["ORT_DISABLE_TELEMETRY"] == "1"
model = Model(Path(MODEL_DIR), 2)


def similarity(question, page):
    a, b = (numpy.frombuffer(model(kind, [text])[0], numpy.int8).astype(float)
            for kind, text in (("query", question), ("passage", page)))
    return float(a @ b / numpy.linalg.norm(a) / numpy.linalg.norm(b))


near = similarity("Wer ist unser Zahnarzt?", "Example Dental Studio. The family's dentist, for check-ups and teeth.")
far = similarity("Wer ist unser Zahnarzt?", "Garden. Prune the roses in winter.")
assert near > far + 0.03, f"Similarity model failed: {near:.3f}, {far:.3f}"
print(f"Similarity model passed {near:.3f} > {far:.3f}")
PY
docker run --rm --network none --read-only --entrypoint git "$image" lfs version
