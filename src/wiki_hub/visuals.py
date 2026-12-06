"""Bounded visual evidence, preserved before email extraction temporaries disappear."""

import hashlib
import json
from pathlib import Path

from .gitstore import ContentError, content_path

MAX_IMAGES = 8
MAX_VISUAL_BYTES = 20_000_000
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


class VisualSources:
    def __init__(self, work, identifier):
        self.work, self.identifier = work, identifier
        self.items = []
        self.total = 0
        self.originals = {}

    def add(self, source, rendered, origin):
        if len(self.items) >= MAX_IMAGES:
            raise ContentError(f"An ingest may contain at most {MAX_IMAGES} visual images.")
        number = len(self.items) + 1
        size = rendered.stat().st_size
        if self.total + size > MAX_VISUAL_BYTES:
            raise ContentError(f"Visual inputs exceed {MAX_VISUAL_BYTES} bytes; split the submission.")
        self.total += size
        if source.parent == self.work / "raw":
            original = str(source.relative_to(self.work))
        elif rendered != source and source in self.originals:
            original = self.originals[source]
        else:
            original = f"raw/{self.identifier}/images/{number}{source.suffix.lower()}"
            (self.work / original).parent.mkdir(parents=True, exist_ok=True)
            (self.work / original).write_bytes(source.read_bytes())
            self.originals[source] = original
        if rendered == source:
            path = original
        else:
            path = f"reference/{self.identifier}/images/{number}{rendered.suffix.lower()}"
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_bytes(rendered.read_bytes())
        self.items.append({"path": path, "source": original, "origin": origin,
                           "sha256": hashlib.sha256((self.work / path).read_bytes()).hexdigest(),
                           "mime_type": MIME[Path(path).suffix.lower()]})
        return path

    def save(self):
        if self.items:
            (self.work / f"reference/{self.identifier}-visuals.json").write_text(
                json.dumps(self.items, ensure_ascii=False, indent=2), encoding="utf-8")


def image_inputs(work, identifier, items):
    """Resolve explicit images only inside this job's preserved content."""
    if not isinstance(items, list) or len(items) > MAX_IMAGES:
        raise ContentError(f"Provide at most {MAX_IMAGES} visual images.")
    result, used, total = [], set(), 0
    for item in items:
        if not isinstance(item, dict):
            raise ContentError("Invalid visual input.")
        name = content_path(item.get("path"))
        path = work / name
        if (not name.startswith((f"raw/{identifier}-", f"reference/{identifier}-",
                                 f"raw/{identifier}/", f"reference/{identifier}/"))
                or name in used or MIME.get(path.suffix.lower()) != item.get("mime_type")):
            raise ContentError("Visual inputs must be unique preserved images for the current job.")
        if any(p.is_symlink() for p in (path, *path.parents) if p != work and work in p.parents):
            raise ContentError("Visual inputs cannot contain symlinks.")
        if not path.is_file():
            raise ContentError("A visual input is missing.")
        total += path.stat().st_size
        if total > MAX_VISUAL_BYTES:
            raise ContentError(f"Visual inputs exceed {MAX_VISUAL_BYTES} bytes.")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != item.get("sha256"):
            raise ContentError("A visual input changed before model delivery.")
        result.append((item, data))
        used.add(name)
    return result
