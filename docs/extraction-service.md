# Source extraction service

`wiki-extractor` runs PDF, Office, email, image, and text parsing in a
separately capped container (no in-process fallback). It has no persistent
volumes, credentials, or wiki access; join only the API and extractor to its
private network and never publish its port. Run one API process and one
extractor process from the same application image.

## Configuration

- `WIKI_EXTRACTION_URL` (required on API, e.g. `http://extractor:8200`).
- `WIKI_UPLOAD_LIMIT` must match on API and extractor (default 33,554,432 bytes
  across up to 20 parts).
- `WIKI_OCR_LANGUAGES` configures installed Tesseract OCR languages (default
  `eng`).
- Linux only: requires tmpfs `/scratch` and a finite cgroup memory limit (the
  [Compose example](../examples/compose.yml) sets 768 MiB RAM, no swap, 128
  PIDs, 512 MiB `/scratch`).

The service also answers the [document reader](reader.md)'s `pages` and
`clean` kinds, which decode photographed documents here, never in the reader.

If an uncertain source transfer leaves a job showing
`Extraction cleanup is pending`, restore the same extractor service so it can
erase scratch and acknowledge the run ID; cancellation and purge wait for that
acknowledgement.

## Disposable container qualification

Run from the repository root with a fake model (no live provider or wiki):

```sh
docker build --build-arg VERSION="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')" \
    --build-arg VCS_REF="$(git rev-parse HEAD)" -t wiki-hub-local .
docker compose -f examples/qualify-extraction.compose.yml run --rm inputs
docker compose -f examples/qualify-extraction.compose.yml up -d --wait extractor
docker compose -f examples/qualify-extraction.compose.yml exec -T extractor \
    cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.swap.max /sys/fs/cgroup/memory.events
docker compose -f examples/qualify-extraction.compose.yml run --rm hub
docker compose -f examples/qualify-extraction.compose.yml exec -T extractor \
    cat /sys/fs/cgroup/memory.events
docker compose -f examples/qualify-extraction.compose.yml exec -T extractor \
    python -c "from pathlib import Path; assert not list(Path('/scratch').iterdir())"
docker compose -f examples/qualify-extraction.compose.yml down -v
```

Confirm `oom_kill` increases on the overload while the Hub stays healthy, the
extractor keeps its container identity with no restart, and `/scratch` is empty.
