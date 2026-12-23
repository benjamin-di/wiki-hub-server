# Document reader

`wiki-reader` reads photographed documents (receipts, invoices, statements)
verbatim with a model and returns the transcription with its page corners. It
is an internal service with no storage: every request except `GET /healthz`
needs a caller token, and it still joins only the private network of its
callers, its extraction service and its model endpoint, never publishing its
port. It runs from the same application image (entrypoint `wiki-reader`).

The reader never decodes images. It asks the
[extraction service](extraction-service.md) whether a file is a photographed
document (WHX1 kind `pages`) and for its upright page JPEGs, forwards those to
the model over the Messages API and validates the answer. Clean copies come
from the extraction service too (WHX1 kind `clean`).

## Configuration

- `WIKI_READER_EXTRACTION_URL` (required, e.g. `http://extractor:8200`): an
  extraction service with the `pages-v1` capability. A dedicated extractor
  keeps reads from waiting behind ingest extraction.
- `WIKI_READER_MODEL_BASE_URL` (required): the model endpoint; the reader
  posts to `<base>/v1/messages`.
- `WIKI_READER_MODEL` (required): the model name sent.
- `WIKI_READER_MODEL_KEY_FILE` (optional): path to a file sent as `x-api-key`;
  read on every call, omitted when unset or missing.
- `WIKI_READER_TOKENS_FILE`: accepted caller tokens, one per line (blank lines
  and `#` comments ignored), re-read on every request. Unset, unreadable or
  empty refuses every request.
- `WIKI_READER_MAX_INFLIGHT` (default `2`): read and clean requests processed
  at once; further requests get `429` without their body being read.
- `WIKI_READER_PORT` (default `8300`).

The reader writes each request's file and results to a private temporary
directory (`TMPDIR`) for the duration of the request; give it a tmpfs that
holds at least three times the 32 MiB file limit.

## API

Callers send `Authorization: Bearer <token>`. The token, a declared
`Content-Length` over 48 MiB and the in-flight limit are checked before the
body is read: `401 {"error": "unauthorized"}`, `413 {"error": "too_large"}`
and `429 {"error": "busy"}`. A body without a length is read up to the same
48 MiB, and one that has not arrived within 60 seconds gets
`408 {"error": "timeout"}`. The request body and decoded file are released once the file is handed
to the extraction service, before the model call.

`POST /v1/read` takes `{"filename", "mime_type", "content_base64"}` (at most
32 MiB decoded). Eligibility is decided from the bytes:

- Photos: JPEG, PNG, WebP and single-frame HEIC/HEIF, one page each.
- PDFs with no text at all whose every page is exactly one embedded image, at
  most 8 pages.
- All pages together at most 60 million pixels, checked from the headers
  before anything is decoded.

Answers:

- `200 {"reader": "model", "text", "markdown", "reading"}`: `markdown` has one
  `## Page N` section per page; `text` is `markdown` under the line
  `Extraction: model transcription; verify against the preserved original.`
  (at most 200,000 characters). `reading` is
  `{"v": 1, "reader": "model", "model", "doc_kind", "title", "doc_date", "pages": [{"page", "width", "height", "quad"}]}`
  with each `quad` (top-left, top-right, bottom-right, bottom-left) in the
  upright page's full-resolution pixels, or `null` when the model gave no
  usable corners. Unpaired surrogates and NULs are replaced.
- `200 {"reader": "none", "reason"}` with `not_photo`, `over_budget`,
  `undecodable` or `too_many_pages`: read the file with ordinary OCR.
- `429 {"error": "busy"}`: the extraction service or the model is busy.
- `502 {"error": "model_unusable"}` for an answer without a transcription and
  its `---META---` object, or whose Markdown lacks exactly one non-empty
  `## Page N` section for each page, in order (`[illegible]` counts as
  content); other failures are `5xx`. `400`/`413` for malformed or oversized
  requests.

`POST /v1/clean` takes the same fields plus a stored `reading` and returns
`application/pdf`: every page upright; pages with a valid `quad` cropped and
straightened with a 1% margin; at most 3000 px on the long edge at 150 dpi.
It answers `404 {"error": "no_clean_copy"}` when the file's page count or
sizes no longer match the reading, and `429` while busy.

`GET /healthz` answers `{"ok": true}`; it does not check the extraction
service or the model.

Callers keep their own storage and access rules, and fall back to their
existing OCR whenever the reader answers `none`, `429` or fails.

## Extraction kinds

Both kinds take one part and use the extraction service's run reservation,
`429` busy answers, memory limit and scratch erasure.

- `pages` returns `{"eligible", "reason", "pages": [{"width", "height", "scale"}]}`
  and `pages/N.jpg` per page (upright, long edge at most 2000 px, quality 85).
  A JPEG pixel `(x, y)` is page pixel `(x / scale, y / scale)`.
- `clean` takes the reading's page sizes and corners in the request header and
  returns `clean.pdf`, or fails with `no_clean_copy`.
