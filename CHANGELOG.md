# Changelog

All notable changes are recorded here. This project follows Semantic Versioning.

## [7.1.8] - 2026-12-27

### Fixed

- Preserve unpublished pages and output files when restoring a writable Drive view is interrupted. Recovery keeps edits private if write access no longer applies.

### Upgrade

- Action required: none.
- Rollback: Compatible with the 7.1.7 on-disk format. Resolve interrupted views and preserve any private recovery copies before reverting to 7.1.7. Its cleanup can discard staged edits.

## [7.1.7] - 2026-12-26

### Changed

- Explore a fictional company’s changing revenue forecast on GitHub before setting up a server. Compare three saved wiki pages with the original reports and inspect both Git diffs.
- The README now separates the research example from the hands-on upload walkthrough and links to assistant setup and page history.

### Upgrade

- Action required: none.
- Rollback: compatible with `7.1.6`. No changes to application state or configuration.

## [7.1.6] - 2026-12-26

### Fixed

- The self-hosting guide now starts from a release archive and the matching prebuilt image. Building from source requires a Git checkout.
- The first-use guide shows how to check a changed schedule against two sources, wait for a successful import and read a specific revision.
- Clarified when the model worker can make a second request to correct citations. Moved access recovery and copy management into the documentation.

### Upgrade

- Action required: none.
- Rollback: compatible with `7.1.5`. No changes to application state or configuration.

## [7.1.5] - 2026-12-23

### Security

- Refused requests no longer reveal that a private wiki exists. Moving, deleting or creating a folder on the network drive, and invalid copy, maintenance or ownership requests, are answered as for a wiki that does not exist.
- Moving a file between two names on the network drive no longer tells whether they belong to the same wiki.
- An agent without access to a wiki is no longer told that the wiki is archived, deleted or changing owner.
- Photographed documents still waiting to be read are not sent to the document reader once the person who added them loses access, or the wiki is archived or deleted.
- An upload to the document reader that stalls for 60 seconds is refused with `408` and frees its place for other callers.
- Logs no longer contain the names of files sent to the document reader, or page names from a failed citation check.

### Upgrade

- Action required: none.
- Rollback: compatible with `7.1.4`, `7.1.3`, `7.1.2`, `7.1.1`, `7.1.0` and `7.0.0`.

## [7.1.4] - 2026-12-23

### Security

- A small PDF with an oversized character map no longer makes the extractor use more than 1 GB of memory (GHSA-vxwm-8m4v-3m2w). `pypdf` 7.2 or later is now required.
- Update `soupsieve` (GHSA-mmhr-3c5m-f64f), `dnspython` (GHSA-vvf4-9x63-8xvv) and `opentelemetry-api` (GHSA-mf5v-w3w3-f6cg) to fixed versions.

### Upgrade

- Action required: none.
- Rollback: compatible with `7.1.3`, `7.1.2`, `7.1.1`, `7.1.0` and `7.0.0`.

## [7.1.3] - 2026-12-23

### Changed

- Search ranks a page by its best section and, to a smaller extent, by terms found elsewhere on it, so a page covering the whole question rises above one that repeats a part of it.
- Closeness in meaning counts for less than matching words when both rankings are combined.

### Fixed

- Reorganizing a wiki may write `wiki/index.md` without citations. It used to fail the first model pass and need a second. An ingest that writes the index must still cite its source.

### Upgrade

- Action required: none.
- Rollback: compatible with `7.1.2`, `7.1.1`, `7.1.0` and `7.0.0`.

## [7.1.2] - 2026-12-23

### Changed

- The public release now includes 7.1. It carries everything listed under 7.1.0 and 7.1.1; the application is the same as 7.1.1.

### Upgrade

- Action required: none.
- Rollback: compatible with `7.1.1`, `7.1.0` and `7.0.0`.

## [7.1.1] - 2026-12-22

### Fixed

- `wiki-embedder` starts in the released image. In 7.1.0 its bundled model could not be read by the service user; search matched words only. Allow the service 1 GiB of memory.
- The image turns off ONNX Runtime's usage reporting to its vendor (`ORT_DISABLE_TELEMETRY=1`). The runtime was already part of document extraction. Installations outside the image should set the same variable.
- A quoted phrase longer than 24 words keeps symbols such as emoji where it is shortened.

### Upgrade

- Action required: none.
- Rollback: compatible with `7.1.0` and `7.0.0`.

## [7.1.0] - 2026-12-22

### Changed

- Search ranks pages by their best matching section and weighs each term by how rare it is across all wikis the caller can read, so a short, relevant page is no longer buried by long ones or by another wiki. Question words are ignored beside real terms, one complete match no longer hides partial matches elsewhere, and index, log and `wiki/archive/` pages rank low.
- Quoted phrases are required in every result unless no page has them. Chinese and Japanese text matches without spaces.
- After a change, only files whose content changed are indexed again.
- `wiki_pages` stops near 20,000 characters, continues with `start`, and lists one folder with `folder`. Session tools are listed only when the server offers hosted sessions.
- The ingest worker is told to keep `wiki/index.md` a short map of main pages, without news or change notes, and not to read an index over 64 KB whole or add to it.

### Added

- Search by meaning: the optional `wiki-embedder` service runs a small multilingual model locally, so a question can find a page that uses other words or another language. Set `WIKI_EMBEDDER_URL` to enable it; without it, or while it is stopped, search matches words. See `docs/search.md`.
- Wiki descriptions: a Manager can say what a wiki covers in its settings page, with `wiki settings WIKI --description TEXT`, or through `POST /api/wikis/{slug}/settings`. People and assistants see it in the wiki list. Without one, the list still shows the opening of the index page. A new wiki's purpose becomes its description.
- Search hits name the question's terms their page lacks in `missing`, and `match` can be `similar` when results are only close in meaning.

### Fixed

- A maintenance run that finds nothing to change now completes with a note instead of failing.
- Long YAML front matter no longer turns `---` into a page's title or hides its tags, long headings in results are cut to 200 characters, and a match deep inside a long line is shown.

### Upgrade

- Action required: none from `7.0.0`. Supported starting points are `6.0.0` through `7.0.0` (`5.x` deployments must upgrade through `6.x` first). Coming from `6.x`, a deployment that runs `wiki-reader` must first set `WIKI_READER_MODEL`, and `WIKI_READER_MODEL_KEY_FILE` if its model gateway needs an API key. Search indexes are rebuilt in the background after the first start; a search may wait for its wiki's rebuild. Deployments outside the container image need SQLite 3.43 or later. To enable search by meaning, run the new `wiki-embedder` entrypoint on a private network shared only with the server and set `WIKI_EMBEDDER_URL`.
- Rollback: compatible with `7.0.0`. The older version rebuilds its own search indexes and ignores saved descriptions.

## [7.0.0] - 2026-12-21

### Changed

- **Breaking:** Require `WIKI_READER_MODEL` when starting `wiki-reader` and remove the default path for optional `WIKI_READER_MODEL_KEY_FILE` (omit `x-api-key` when unset); configure `WIKI_READER_MODEL` (and optional `WIKI_READER_MODEL_KEY_FILE` when your model gateway requires an API key) explicitly (#133).

### Upgrade

- Action required: Supported starting points are `6.0.0` through `6.15.1` (including skipped `6.x` releases; `5.x` deployments must upgrade through `6.x` first). No new runtime dependencies. Before upgrading a deployment that runs `wiki-reader`, set `WIKI_READER_MODEL` explicitly and set optional `WIKI_READER_MODEL_KEY_FILE` if your model gateway requires an API key. Deployments not running `wiki-reader` require no changes.
- Rollback: not automatic for configurations relying on removed `wiki-reader` defaults; state format is unchanged, so deployments that set `WIKI_READER_MODEL` (and optional `WIKI_READER_MODEL_KEY_FILE` when needed) explicitly can roll back to 6.15.1 without state changes.

## [6.15.1] - 2026-12-14

### Fixed

- Support OpenCloud Desktop's authenticated post-login WebFinger instance lookup (`GET /.well-known/webfinger?resource=acct:me@<host>`) gated on human-only bearer auth, returning the `http://webfinger.opencloud/rel/server-instance` link so new desktop client logins succeed.

### Upgrade

- Action required: none.
- Rollback: compatible with previous version.

## [6.15.0] - 2026-12-12

### Changed

- Create a wiki in the browser with just a title, even if someone else already uses it. Wiki Hub generates a permanent ID with a random suffix. You can still choose a custom ID under Advanced.
- My wikis emphasizes titles and ownership. Settings explains how optional aliases differ from permanent IDs.
- When the browser cannot confirm creation, it directs you to check My wikis and Creation attempts before starting again.

### Upgrade

- Action required: none. Existing links, aliases, sync folders and API requests keep working.
- Rollback: compatible with 6.14.0. Generated IDs are ordinary wiki IDs and require no migration.

## [6.14.0] - 2026-12-10

### Added

- Wiki ingestion integration with the shared document reader (`WIKI_READER_URL`, `WIKI_READER_TOKEN_FILE`): candidate images and photo-only PDFs are transcribed verbatim by `wiki-reader` for their reference text, and a cropped, straightened clean PDF (`<stem>.clean.pdf`, collision-checked) is stored next to the untouched raw file in the vault.
- Transparent fallback to the sandboxed OCR extractor whenever the reader is unconfigured, missing a token, returns `none`, is busy (`429`), rejects the token (`401`), fails, or returns an incomplete answer.

### Upgrade

- Action required: optional; configure `WIKI_READER_URL` and `WIKI_READER_TOKEN_FILE` to enable reader transcription and clean PDFs during wiki ingest (unset keeps existing OCR extraction).
- Rollback: compatible rollback to `6.13.0` (stored `.clean.pdf` files are ordinary vault files and can be left in place or deleted).

## [6.13.0] - 2026-12-10

### Added

- Shared document reader service (`wiki-reader` entrypoint, `POST /v1/read`, `POST /v1/clean`, `GET /healthz`) for verbatim vision-model transcription and clean PDF rendering of photos and photo-only PDFs.
- Sandboxed extractor `pages` and `clean` request kinds so untrusted image/HEIC/PDF decoding and clean PDF rendering stay inside the credential-free extractor container.
- Per-caller bearer token authentication (`WIKI_READER_TOKENS_FILE`, reloaded per request), concurrency admission cap (`WIKI_READER_MAX_INFLIGHT`), pre-parse JSON structural cap, and multi-page completeness validation.

### Upgrade

- Action required: none for existing `wiki-hub` or extractor deployments; operators enabling the optional `wiki-reader` service configure its model key and caller tokens file.
- Rollback: compatible rollback to `6.12.12`.

## [6.12.12] - 2026-12-09

### Fixed

- `make check-browser` runs the browser-diagnostics test only when it is present, so the public package's browser checks run again instead of collecting nothing.

### Upgrade

- Action required: none.
- Rollback: compatible rollback to `6.12.11`.

## [6.12.11] - 2026-12-09

### Fixed

- The public package's test suite no longer includes the internal CI browser-diagnostics helper test, which failed wherever the shared helper is absent.

### Upgrade

- Action required: none.
- Rollback: compatible rollback to `6.12.10`.

## [6.12.10] - 2026-12-09

### Fixed
- The test suite resolves the shared browser-diagnostics helper only from an external diagnostics environment variable or a sibling checkout, no longer from a hard-coded home-directory path.

### Upgrade
- Action required: none.
- Rollback: compatible rollback to `6.12.9`.

## [6.12.9] - 2026-12-07

### Fixed
- Report a distinct busy message when WHX1 `PUT /v1/runs/{id}` exhausts `busy_wait_seconds` on HTTP `429` instead of claiming the extraction service is unavailable.

### Upgrade
- Action required: none.
- Rollback: compatible rollback to `6.12.8`.

## [6.12.8] - 2026-12-06

### Fixed

- Batch `list_wikis()` and `wiki_label()` catalog reads through a single SQLite snapshot connection and skip redundant post-loop checks when `include_descriptions=False`.
- Add `Forgejo.branch_tip()` with bounded `(slug, sha)` overview caching and concurrent refreshes in `list_wikis()`, keeping direct Git pushes immediately visible while avoiding repeated `git fetch` calls for unchanged wikis.
- Replace the Python `git-askpass` launcher with a POSIX `/bin/sh` origin-matching script preserving `WIKI_GIT_ALLOWED_URLS` normalization and fail-closed rejection.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.12.7 application state, catalog, and configuration.

## [6.12.7] - 2026-12-06

### Fixed

- Supply `extraction_url="http://extractor:8200"` in the public `Release` workflow image smoke test so `create_app(settings)` passes `WIKI_EXTRACTION_URL` validation.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.12.6 application state, catalog, and configuration.

## [6.12.6] - 2026-12-06

### Fixed

- Avoid Playwright strict-mode ambiguity on duplicate `Reopening…` status pills in `tests/test_web_browser.py`.
- Write the `locked` initializing marker on the synthetic admin stub in `tests/test_worktree_ownership.py` so `git fetch` auto-gc cannot prune it before `worktree()` checks it.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.12.5 application state, catalog, and configuration.

## [6.12.5] - 2026-12-06

### Fixed

- Install `poppler-utils` in the public CI workflow (`test` job) and scope Windows credential CI away from POSIX-specific sync tests.
- Avoid Playwright strict-mode ambiguity on duplicate `Archiving…` status pills in `tests/test_web_browser.py`.
- Compute a baseline-safe `RLIMIT_NOFILE` ceiling below the 150-level directory depth in `tests/test_worktree_ownership.py` so Python 3.13 xdist workers do not fail on inherited open descriptors.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.12.4 application state, catalog, and configuration.

## [6.12.4] - 2026-12-06

### Fixed

- Guard `publish/check.py` loading in `tests/test_doc_invariants.py` when `publish/` is absent in exported public trees.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.12.3 application state, catalog, and configuration.

## [6.12.3] - 2026-12-06

### Changed

- Prune redundant documentation and enforce MCP, configuration, and link invariants.
- Sanitize test fixtures, changelog entries, and public export configuration for clean public mirror releases.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.12.2 application state, catalog, and configuration.

## [6.12.2] - 2026-12-05

### Fixed

- Degrade gracefully to OCR and PDF text when oversized or high-PPI image PDF pages exceed the 8-visual budget or fail visual rendering, instead of aborting the entire ingest job.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.12.1 application state, catalog, and configuration.

## [6.12.1] - 2026-12-04

### Fixed

- Account PDF raster and inline stencil images once per page (`count` records per-page object count) in `wiki_hub.extraction.pdf_image_pages()`, preventing multi-stencil PDFs with >512 inline glyph masks from hitting the 512-part ingest limit while adding a 20,000 raw image-object DoS guard (`MAX_PDF_IMAGE_OBJECTS`).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.12.0 application state, catalog, and configuration.

## [6.12.0] - 2026-12-03

### Added

- Install German (`tesseract-ocr-deu`) and Portuguese (`tesseract-ocr-por`) Tesseract OCR language packs in the `wiki-extractor` runtime image.

### Fixed

- Retry `429 Busy` extractor reservations with bounded exponential backoff in `ExtractionClient` so concurrent callers share `wiki-extractor` cleanly without spurious failures.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.11.1 application state, catalog, and configuration.

## [6.11.1] - 2026-12-02

### Fixed

- Bound uvicorn graceful shutdown to 5s in `wiki_hub.server.main` so container `SIGTERM` drains cleanly instead of hanging until Docker's 30s `SIGKILL`.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.11.0 application state, catalog, and configuration.

## [6.11.0] - 2026-12-02

### Added

- Compute `changed_pages` (`wiki/` and `output/` paths modified in the commit) on all completed `ingest` jobs and expose `changed_pages` on `wiki_ingest_status` and `wiki_jobs` responses.

### Upgrade

- Action required: none (additive `changed_pages` field on completed ingest job responses).
- Rollback: compatible with 6.10.0 application state, catalog, and configuration.

## [6.10.0] - 2026-12-02

### Added

- Add read-only `GET /api/wikis/{slug}/tree` manifest endpoint returning `{wiki, revision, files: [{path, size, sha256, lfs}]}` for regular content blobs without smudging Git LFS, with live grant, suspension, archive, and trash enforcement (#131).
- Allow `GET /api/wikis/{slug}/document` to stream legacy non-LFS `raw/` Git blobs with bounded memory while rejecting directories, symlinks, and malformed LFS pointers (#131).

### Upgrade

- Action required: none (additive read-only HTTP endpoint and backward-compatible non-LFS `raw/` fallback).
- Rollback: compatible with 6.9.0 application state, catalog, and configuration.

## [6.9.0] - 2026-11-30

### Added

- Add `WIKI_MAX_CONCURRENT_MODELS` (default `1`) so separate wikis can run ingest/maintenance model jobs concurrently while keeping per-wiki `write_lock` serialization intact.
- Expose optional `attachments` and `bundle_name` on MCP `wiki_ingest` so MCP clients and Assistant can submit multi-part bundles in a single ingest job.

### Fixed

- Enable SQLite WAL mode and `busy_timeout=30000` on `worktree-ownership.db` for concurrent cross-wiki worktree operations.
- Pass `folder_name=True` for non-Drive multi-part bundles during `filing-v1` declaration/destination handling (accepting extensionless bundle directory names and preserving explicit `bundle_name`) and list all provisional `raw/<job_id>-*` paths in `run_model` prompts and citation-retry feedback.

### Upgrade

- Action required: none (`WIKI_MAX_CONCURRENT_MODELS` defaults to `1`; set to `3` in deployment alongside `INGEST_MAX_RUNS=3` to enable cross-wiki parallelism).
- Rollback: compatible with 6.8.0–6.8.1 application state, catalog and configuration.

## [6.8.1] - 2026-11-30

### Fixed

- Ignore inline-code directory mentions (`raw/.../` or existing directory prefixes under `raw/` or `reference/`) during citation validation when direct file citations are present, while continuing to reject directory-only pages and unresolved file citations.
- Collect and report all citation validation errors across all changed pages in `validate_edits()` and `_validate_working_citations()` so the single bounded correction retry can fix multi-file issues in one pass.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.8.0 application state, catalog and configuration.

## [6.8.0] - 2026-11-29

### Added

- Add explicit `on_unsupported="archive"` opt-in on `wiki_ingest` and `/api/wikis/{wiki}/submissions` (default `"fail"`) so unrecognized binary/CAD attachments can be preserved untouched in `raw/` (Git LFS, with short ingest job ID prefix in `raw/unfiled/`) without writing a fake reference or blocking future `reference-backfill`.
- Partition standalone format detection so corrupt, encrypted, or mis-encoded files of supported formats continue to fail loudly while unrecognized binary, non-Office ZIP, ISO-BMFF, and non-prose CAD text formats raise `UnsupportedFormatError`.
- Add pure-Python bounded DWFx/XPS extraction (`descriptor.xml` sheet inventory in `plotOrder`, `CoreProperties.xml`, `.dsd` metadata, streaming `<Glyphs>` text, and unverified digital-signature notice) with zero new runtime dependencies.

### Upgrade

- Action required: none (additive nullable `jobs` columns `on_unsupported`, `extraction_status`, and `unextracted_sources`).
- Rollback: compatible with 6.3.3–6.7.5 application state, catalog and configuration.

## [6.7.5] - 2026-11-28

### Fixed

- Exclude the repository owner from collaborator projection and convergence checks in `Forgejo.project_repository_access()` and `confirm_repository_access()` so legacy wikis (`repo_owner == forgejo.username(owner)`) restore cleanly from Trash.
- Stage hosted `_sync_raw()` file copies inside a `part-wr<number>-<slug>-raw-<uuid>` directory so an unclean crash leaves a directory recognized and cleaned up by `recover_hosted()` and `archive_epoch()`.
- Set `$ErrorActionPreference = 'Continue'` locally inside `Invoke-WikiDriveNet` in `drive_windows.ps1` so `net.exe` stderr does not trigger a terminating `NativeCommandError` on Windows PowerShell 5.1.
- Validate non-empty payloads and `source_name()` UTF-8 byte length in WebDAV `_handle_raw_drop()` before queuing ingest jobs.
- Parse unindented YAML block sequence items (`- item`) under `tags:` and `aliases:` in `search.frontmatter()`.
- Omit wikis archived concurrently during `describe()` from `Service.list_wikis(include_archived=False)`, and fall back to `"source"` when `Path(source).suffix` fails `source_name()` during reference backfill.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.7.4 application state, catalog and configuration.

## [6.7.4] - 2026-11-27

### Fixed

- Raise uvicorn HTTP keep-alive timeout to 65 seconds across server, extractor, and runner entrypoints so reverse proxies can reuse idle upstream connections across 60-second windows.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.7.3.

## [6.7.3] - 2026-11-27

### Fixed

- Delete `drive_drops` rows during `State.finish_purge()` so dropped file metadata does not persist after permanent wiki purge, and guard `Lifecycle.trash_loop()` against unexpected `maintain_trash()` exceptions so transient SQLite errors do not terminate background maintenance.
- Map suffix-mismatched top-level PDF and Office files back to their original `raw/` path in `VisualSources.originals` so large misnamed PDFs do not duplicate into `raw/<id>/images/1.pdf`, and allow 0-byte LFS originals in the remote extractor service to match `metadata()` and in-process `extract_bundle()`.
- Catch `UnicodeError` when reading a legacy source manifest in `refile.legacy_manifests()` so unreadable manifests raise `ContentError` cleanly.
- Handle `importing` wikis in `GET`/`POST /ui/api/wikis/{slug}/sources` without returning a spurious `403 access_lost`, and gate the `#conversation-page` workspace panel in `wiki.html` on `wiki.status == 'ready'`.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.7.2 application state, catalog and configuration.

## [6.7.2] - 2026-11-27

### Fixed

- Resolve repo-root Markdown links (`reference/`, `output/`, `wiki/`) correctly in the browser page reader and suppress `raw/` links as intended; guard `BrowserWeb.controls()` archive `pending_check` against concurrent wiki purge; and abort hosted conversation creation if the workspace closes during confirmation.
- Add a Windows PowerShell 5.1 response-stream fallback in `Get-WikiDriveErrorBody` so OAuth2 device-flow `authorization_pending` polling and API errors work on PowerShell 5.1.
- Pass `directory=True`/`directory=folder` to `ignored_name()` and `safe_path()` in Drive edit scanning, Drive drop discovery, and folder filing declarations so 8-hex-character folders (including `YYYYMMDD` date folders) are no longer silently ignored or skipped; match exact staging directory regexes in `Drive.archive_epoch()`; recover from corrupted Windows keyring entries on `wiki login`; and keep `requested_write=True` for human copies cloned via `wiki sync --all --discover`.
- Skip `.gitignore` under `raw/` and `reference/` during maintenance runs; sanitize bundle folder stems ending in ignored suffixes (`.tmp`, `.bak`, `~`, etc.); disable concurrent auto-merge in `GitStore.rollback()`; restrict XLSX internal package-path validation to `TargetMode="Internal"`; and align `search.frontmatter()` and `search.title()` on LF-only line splitting.
- Exclude `dav_oidc_client_id` from workload agent registration; align `Service.create()` title validation with `rename()` while allowing legacy titles to be renamed; release `admission_lock` before awaiting `job()` in `Service.maintain()`; re-check `status == "queued"` inside locks in `Service.backfill()`; decouple `Service.undo_ingest()` from Drive `copies_allowed`; and validate `closing` and 40-hex `revision` before locking or recording jobs in `Service.rollback()`.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.7.1 application state, catalog and configuration.

## [6.7.1] - 2026-11-27

### Fixed

- Reject NUL bytes in search queries before FTS5 matching so malformed queries cannot crash SQLite, delete on-disk indexes, or trigger full repository fallback scans.
- Keep trashed repositories sealed during `user_status` and `user_settings` updates without re-adding Forgejo collaborators, and tolerate already-deleted repositories during `purging` while preserving archived-wiki collaborator behavior.
- Reject `importing` wikis in `Service.archive()`, guard `rename`/`undo_ingest`/`rollback` error paths against concurrent wiki purge, raise `ContentError` on invalid job cursors and non-UTF-8 reads, and add `HTTPService.undo_ingest` for local `wiki mcp`.
- Use a private sentinel in the extraction stream so payload chunks matching `WHX1-END` cannot truncate extraction; anchor `pdfinfo` page-size matching and use the authoritative `Pages:` count with `MAX_PARTS` fast-fail; fix whitespace-only bundle stems, SVG `<script>`/`<style>` citation exclusion, and `refile` rewriting of `Visual input:` lines and `*-visuals.json` `origin` paths.
- Scope generic browser form submission to `.manage-form[data-endpoint]` (stopping duplicate `POST .../undefined` requests on `#short-name-form` and `#agent-share-form`), enforce same-origin checks unconditionally on `POST /auth/logout`, fix hosted workspace panel idle/stale/closed session handling, include non-searchable `output/` files in the wiki overview, and report `access_lost` on denied `short-name` edits.
- Make `Workspaces.stop()` idempotent on closed sessions, preserve file extensions and `"your file"` labels for displaced `output/` files in `Drive._keep_staged()`, skip `epoch-*` directories in `Drive._finish_retirements()`, and harden WebDAV virtual directory reconciliation, `MKCOL` locking, `DELETE` drop checks, `MOVE` cleanup, and `wiki/` ETag hashing.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.7.0 application state, catalog and configuration.

## [6.7.0] - 2026-11-27

### Added

- Add an optional **Apps** switcher to the signed-in browser shell, configured with `SIGNIN_WINDOW_SUITE` (a `signin-window` suite directory in JSON). When it is set, browser sign-in also requests the `groups` scope and keeps the validated group names in the encrypted browser session, only to choose which links to show; they are never used for access control. Group names are read once at sign-in; token refreshes are unchanged. The switcher is absent on signed-out, sign-in, refused and error pages, and when the variable is unset or malformed.

### Upgrade

- Action required: none unless enabling the switcher; then set `SIGNIN_WINDOW_SUITE` and permit the `groups` scope on the browser OIDC client.
- Rollback: compatible with 6.3.3–6.6.0 application state, catalog and configuration.

## [6.6.0] - 2026-11-27

### Changed

- Restyle the browser shell and every server-rendered page with the shared suite visual language: warm neutral light theme and matching dark theme, elevated cards, ink primary buttons, a top bar with a letter mark and account chip, pill badges with status tones, and a more readable page view. Routes, forms, CSRF checks, the content security policy and client hooks are unchanged.
- Creation attempts show their state as a badge instead of inline text.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.5.4 application state, catalog and configuration.

## [6.5.4] - 2026-11-26

### Fixed

- Reconcile orphaned pre-hardening `worktrees`-only ledger rows for terminal jobs before running `git.cleanup()` in `prune_stale_workspaces()`, preventing stale rows on one wiki from deadlocking workspace cleanup across all wikis (#128).
- Log the `ContentError` reason on `prune_stale_workspaces()` warnings instead of only the exception class name (#128).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.5.3 application state, catalog and configuration.

## [6.5.3] - 2026-11-26

### Fixed

- Omit redundant visual image inputs on citation-correction retries (`run_id = <job_id>-retry`) in `Service.run_model()` so visual ingests that trigger a citation retry are not rejected with HTTP 400 by the ingest sandbox, and accept `<vault>-retry` `run_id` values in the standalone runner.
- Include the offending Markdown page path and the job's exact `raw/` and `reference/` file paths in citation-correction retry feedback, remove the stale `evidence_paths` reference, and explicitly warn against putting folder paths like `` `raw/emails/` `` in backticks.
- Log the worker's sanitized HTTP error detail when the ingest sandbox refuses a job.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.5.2 application state, catalog and configuration.

## [6.5.2] - 2026-11-25

### Fixed

- Handle Forgejo 17 HTTP 422 from collaborator removal by confirming user absence (`GET /users/{username} == 404`) before treating removal as complete, preventing false HTTP 503 failures when revoking services or removing grants for accounts without a Forgejo user.
- Persist `revocation_pending` on agents so a mid-revocation backend outage returns HTTP 202 and keeps the service visible in a **Pending revocations** panel on `/agents` with a **Retry revocation** button until Git copy cleanup finishes.
- Log sanitized warnings when browser backend operations fail (`GitError`, `ForgejoError`, `DriveError`), and skip unnecessary Drive projection for agent-only grant and revocation changes.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.5.1 application state, catalog and configuration.

## [6.5.1] - 2026-11-25

### Changed

- Rank curated `wiki/` pages ahead of raw `reference/` files in both single-wiki FTS5 search and cross-wiki result merging (and the no-FTS scan fallback).
- Parse YAML frontmatter (`title`, `aliases`, `tags`) in search indexing, weight aliases and tags above body mentions, return the resolved page `title` on search hits, and skip YAML frontmatter when choosing snippet windows and outline headings; disposable per-wiki FTS5 indexes rebuild automatically (`SCHEMA` 4 to 5).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.5.0 application state, catalog and configuration.

## [6.5.0] - 2026-11-25

### Added

- Add real Forgejo adapter lifecycle browser E2E coverage and web surface ratchet entries.

### Fixed

- Clarify ingest and maintenance prompts to cite exact file paths under `raw/` and `reference/` rather than directory/folder paths.
- Add a single bounded citation-validation correction pass during ingest and maintenance so unresolved citation errors (such as accidental directory citations) are fed back to the worker and fixed before publication while preserving strict file-level citation and refile invariants.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.4.1 application state, catalog and configuration.

## [6.4.1] - 2026-11-25

### Changed

- Redesign the Wiki access (`/agents`) page with a summary bar, compact grouped rows for services and apps, activity-based sorting with staleness and unused pills, expandable wiki-grant summaries, relative last-used times, and friendly labels for known and dynamic client IDs.
- Remove the browser `/search` page, navigation link, and inline wiki/page search forms while keeping the HTTP search API (`/api/search`, `/api/wikis/{slug}/search`), CLI, and MCP `wiki_search` tool unchanged.
- Replace Wiki CLI user-facing copy with the MCP endpoint on the Connections page.

### Fixed

- Enable ID-verified permanent deletion in Forgejo and add browser E2E coverage.
- Resolve soaking browser E2E failures and fix rollback-check assertions for 6.x unchanged schema and grant tombstone pruning.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3–6.4.0 application state, catalog and configuration.

## [6.4.0] - 2026-11-24

### Changed

- Skip unused overview fetches in `effective_access`, `drive_status`, and WebDAV `_accessible_wikis` (#119).

### Added

- Support optional `include_descriptions` parameter (default `true`) on `Service.list_wikis()`, MCP `wiki_list`, `GET /api/wikis`, and `HTTPService.list_wikis()` so grant-only callers skip per-wiki remote `git fetch` overview lookups while preserving all access, archive, and trash checks (#119).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3, 6.3.4, 6.3.5, and 6.3.6 application state, catalog and configuration.

## [6.3.6] - 2026-11-24

### Fixed

- Harden permanent wiki purge and worktree cleanup with durable rollback-compatible identity bindings (`worktree_identities` binding `(st_dev, st_ino, fs_gen)` and Git admin directory tokens while keeping the 5-column `worktrees` table intact for rollback), per-instance 256-bit secret managed-workspace markers, atomic `CLEANED` / `EMPTY_ONLY` / `PURGED_MANAGED` / `WORKTREES_PURGED` sentinels across current and former roots, and iterative O(1)-fd `safe_remove_verified()` handling >4,096-byte `PATH_MAX` trees and mode-`000` repair rollback without re-resolving pathnames (#114).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3, 6.3.4, and 6.3.5 application state, catalog and configuration.

## [6.3.5] - 2026-11-24

### Fixed

- Fail closed on partially configured Pocket ID directory settings and malformed directory responses, and apply case-sensitive namespace filtering consistently in `/administration` account listing (#118).
- Store DAV pending-drop spools in rollback-compatible flat wiki-prefixed files (`dav-drops/<slug>.<uuid32>.bin`) using no-follow `dir_fd` creation and cleanup so both `v6.3.3` rollbacks and interrupted-write purges remain safe (#118).
- Preserve virtual ancestors during virtual-over-tracked DAV `MOVE`, run virtual-dir remapping inside the shielded push worker, validate directory `MOVE` targets with directory-aware ignore rules, and align `/ui/api/session` search-filter revalidation with `/search` rendering (#118).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3 and 6.3.4 application state, catalog and configuration.

## [6.3.4] - 2026-11-24

### Fixed

- Prune completed `role='none'` grant tombstones on revocation completion and startup, and restrict `/administration` account listing (`BrowserState.people()`) to subjects with cached profiles or active/pending state (`grants`, `user_status`, `copy_settings`, `drive_devices`, `wikis`, and active `agents`) while excluding `agent:` and `client-` subjects.
- Distinguish HTTP 404 (`DirectoryPersonNotFound`) from transient identity-directory outages during profile refresh so accounts missing from the identity provider no longer trigger false directory-outage retry warnings.
- Enforce Pocket ID directory admission on `POST /api/wikis/{slug}/share` for human recipients when `WIKI_DIRECTORY_URL` is configured, caching resolved profiles and returning HTTP 503 on directory outages while continuing to allow `role='none'` revocations without directory lookups.
- Make repeated Markdown heading ID deduplication O(n) and align heading text extraction with rendered softbreaks and image labels (#117).
- Harden DAV pending-drop spool storage and permanent purge under no-follow per-wiki directories (`dav-drops/<slug>/<uuid>.bin`) with strict leaf/owner validation (#117).
- Support virtual-only DAV `MOVE` sources, preserve virtual children and destination ancestors case-sensitively with matching ETags, and enforce RFC 9110 strong `If-Match` comparison (#117).
- Revalidate referenced search-filter and search-result wikis on `/ui/api/session` so revoked or archived search snippets clear on refocus/pageshow (#117).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.3 application state, catalog and configuration.

## [6.3.3] - 2026-11-23

### Fixed

- Fix browser session revalidation on `/wikis/{slug}/view` so non-admin readers are not ejected on window refocus and archived wikis are rejected consistently with the reader route.
- Enforce `If-Match` preconditions on WebDAV directory `DELETE` and `MOVE`, return matching directory ETags on `MOVE`, include role-scoped permissions in nested directory ETags (`DAV_ETAG_EPOCH = v3`), bound concurrent DAV upload buffers with a body timeout, check ancestor and virtual-directory Windows case collisions, start fresh ingest jobs when re-uploading explicitly deleted failed drops, and clean up DAV drop storage during permanent wiki purge.
- Preserve `/search` and `/wikis/{slug}/view?path=...` deep links across browser sign-in, display partial-results notices when global search skips unavailable wikis, and list non-text `output/` artifacts as plain text instead of broken reader links.
- Decode percent-encoded relative Markdown link paths once, add namespaced Unicode-safe heading IDs with matching fragment rewriting, and wrap wide Markdown tables in keyboard-scrollable containers.
- Preserve unsaved member role edits during in-flight Access refreshes, retain open Job details disclosures and keyboard focus across source polling, add roving `tabindex` / arrow-key navigation and accessible dark-mode contrast to `/desktop` OS tabs, clarify observed desktop badges as "Last seen", scope the Connections file-drops link to the signed-in user, and surface clipboard and logout errors cleanly.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.2 application state, catalog and configuration.

## [6.3.2] - 2026-11-23

### Changed

- Re-release `v6.3.1` changes: document OpenCloud Desktop `v4.0.0` reverse-proxy maintenance survival and Windows CFAPI read-only `raw/` overwrite behavior, add the `/desktop` read-only `raw/` restore tip, and mark `docs/drive.md` as legacy (#115).

### Fixed

- Version Spaces/WebDAV directory and space ETags with `DAV_ETAG_EPOCH` (`v2`) so desktop clients re-walk nested subdirectories after metadata upgrades instead of stranding previously failed directories at `md5='_invalid_'` behind unchanged parent ETags (#115).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.0 application state, catalog and configuration.

## [6.3.1] - 2026-11-23

### Changed

- Document OpenCloud Desktop `v4.0.0` reverse-proxy maintenance survival and Windows CFAPI read-only `raw/` overwrite behavior in `docs/dav-spike.md` and `docs/clients.md`, add a read-only `raw/` restore troubleshooting tip to `/desktop`, and mark `docs/drive.md` as legacy (#115).

### Fixed

- Version Spaces/WebDAV directory and space ETags with `DAV_ETAG_EPOCH` (`v2`) so desktop clients re-walk nested subdirectories after metadata upgrades instead of stranding previously failed directories at `md5='_invalid_'` behind unchanged parent ETags (#115).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.3.0 application state, catalog and configuration.

## [6.3.0] - 2026-11-23

### Changed

- Promote OpenCloud Desktop to the primary recommended desktop sync option on `/connections` above the LAN-only SMB Network drive (`(LAN · no install)`), with live connection status and identity-provider authorization link.
- Link `/desktop` from the wiki overview `Use this wiki` panel and display the configured `WIKI_DAV_OIDC_CLIENT_ID` under the friendly **OpenCloud Desktop** label on `Wiki access` (`/agents`).

### Added

- Add a dedicated `/desktop` OpenCloud Desktop setup page (gated on `WIKI_DAV_ENABLED`) with OS-aware install tabs (Windows 11 Microsoft Store / GitHub Releases / `winget`, macOS, Linux), one-click copyable server address, 3-step connect guide, 4-folder usage cheat sheet (`wiki/`, `raw/`, `output/`, `reference/`), and live observed connection status.
- Add a dismissible desktop sync onboarding banner on `My wikis` when `WIKI_DAV_ENABLED=true`, the user has at least one copyable wiki, and the desktop OIDC client has not yet been observed; the banner hides automatically once connected.
- Document the OpenCloud Desktop Web UI onboarding surface in `docs/dav-spike.md`.

### Upgrade

- Action required: none. New UI elements are gated on `WIKI_DAV_ENABLED=true`.
- Rollback: compatible with 6.2.5 application state, catalog and configuration.

## [6.2.5] - 2026-11-23

### Changed

- Re-enable automated CI image digest promotion.

### Fixed

- Harden permanent wiki purge (`GitStore.inventory_worktrees()`, `GitStore.cleanup()`, and `lifecycle.safe_remove()`) against relocated worktree ledger rows after `git worktree move`, externally replaced sealed worktrees, and `PATH_MAX` (>4,096 byte) nested directory trees so unrelated directories are never deleted and broken `.git` pointers are never stranded (#114).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.2.4 application state, catalog and configuration.

## [6.2.4] - 2026-11-23

### Changed

- Temporarily roll back automated CI image digest promotion pending a CI artifact-fetch limit fix.
- Document bounded workspace retention settings in `docs/operations.md`.

### Fixed

- Compute and persist `SHA256` checksums for all non-empty Git-tracked blobs (keyed by immutable Git blob OID in `dav-spike.db` via streaming `git cat-file --batch`), emit `<oc:checksums>` in `PROPFIND` and `OC-Checksum` on full `200 OK` `GET`/`PUT` responses, and validate client-supplied `OC-Checksum` headers on `PUT` so OpenCloud Desktop `4.0.0` no longer blacklists Git-tracked `wiki/`, `output/`, and `reference/` files with `server reported no checksum` (#112).
- Resolve remaining `#113` findings: align DAV WebFinger fallback scopes with the primary verifier when no dedicated desktop client is configured, seal creation-time `app_worktrees` ownership for rollback/undo retention cleanup, and prune unsealed stale initializing worktree stubs safely (#113).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.2.2 application state, catalog and configuration.

## [6.2.3] - 2026-11-23

### Changed

- Improve `/connections` page hierarchy, status clarity, and device management.

### Fixed

- Report `core.pollinterval` in milliseconds (`30000` for 30s) in DAV OCS capabilities instead of `30` (30ms), stopping OpenCloud Desktop from polling continuously (#112).
- Cache immutable `(slug, head)` Git tree and child-index snapshots in `WikiDav` and coalesce read-path `git.sync()` calls (5s TTL, with forced sync/invalidation on writes and file misses), preventing `PROPFIND` tree walks and `/graph/v1.0/me/drives` from hammering Forgejo and CPU/I/O on large wikis (#112).
- Verify dedicated `dav_oidc` tokens before the MCP/REST verifier in DAV routes to eliminate `audience mismatch` warning spam, and add `X-Content-Type-Options: nosniff` on DAV file downloads (#112).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.2.2 application state, catalog and configuration.

## [6.2.2] - 2026-11-22

### Fixed

- Harden workspace retention pruning and `GitStore.cleanup()`: enforce canonical lock ordering (`copy_lock` -> `write_lock` -> `access_lock` -> `lock`) with non-blocking lock/waiter busy checks and `TRASH_STATES` guards, bound retention configuration values, cover `drive-edit`/`workspace-edit` worktrees, batch job lookups off the event loop with O(`limit`) owned-checkout rank rechecks, exclude self-cleaning `reference-extract`/`refile` jobs from retention slots, refuse Git-locked worktrees before permission changes, repair read-only and mode-`000` subdirectories iteratively with `O_NOFOLLOW`, and stop `trash_loop()` cleanly on shutdown.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.2.1 application state, catalog and configuration.

## [6.2.1] - 2026-11-22

### Fixed

- Use standard `openid offline_access` scopes and enforce exact `client_id` / `azp` matching on the feature-flagged DAV desktop OIDC verifier so stock OpenCloud Desktop authenticates against Pocket ID without RFC 8707 `resource` parameters and stays audience-isolated from the REST/MCP API (#112).
- Reconcile `uncertain` publication jobs on startup and in the 60-second background maintenance loop without racing active wiki locks or replaying unconfirmed pushes (#74).
- Bound retained failed and interrupted job workspaces by age and count (default 24h TTL, max 5 retained) so failed runs cannot leak disk space or bloat cold backups.

### Upgrade

- Action required: none.
- Rollback: compatible with 6.2.0 application state, catalog and configuration.

## [6.2.0] - 2026-11-22

### Added

- Add a feature-flagged (`WIKI_DAV_ENABLED=true`, default off) Spaces and WebDAV desktop sync spike (`/dav/spaces/wikis`, WebFinger, OCS v1/v2 and LibreGraph `/graph/v1.0/me/drives`) for `ownCloud Desktop` and `OpenCloud Desktop` VFS/CFAPI clients, with Git-tree-SHA recursive ETags, per-zone `oc:permissions`, `If-Match` `412` conflict protection, isolated `dav-spike.db` pending `raw/` drop projection and human-only Pocket ID OIDC enforcement (#112).

### Upgrade

- Action required: none. Set `WIKI_DAV_ENABLED=true` (and optional `WIKI_DAV_OIDC_CLIENT_ID`) only when qualifying the Phase 0 desktop sync spike.
- Rollback: compatible with 6.1.0 application state, catalog and configuration.

## [6.1.0] - 2026-11-22

### Changed

- Style `/drive/status` in a standard panel/table with an empty state, link it from `/connections`, and highlight the active tab with `aria-current="page"`.

### Added

- Read-only browser wiki viewing and search: `/wikis/{slug}` renders `wiki/index.md` as inert Markdown with clickable internal links and lists `wiki/`, `output/` and `reference/` files; `/wikis/{slug}/view` renders pages and text files; `/search` queries the FTS5 index across authorized wikis (#111).

### Fixed

- Keep oversized text-only PDFs from failing extraction when visual limits or rendering fail, while keeping mandatory raster/empty pages fail-closed (#104).
- Exclude legacy non-UTF-8 surrogate-escaped paths from missing-file suggestions so error JSON always encodes cleanly (#104).
- Check stderr when detecting Windows `net use /REQUIREPRIVACY` support.
- Refresh stale documentation for `docs/ingest-runner.md`, `docs/roadmap.md`, `docs/permission-ui-plan.md`, `docs/drive.md` and `CHANGELOG.md` (#104).

### Upgrade

- Action required: none.
- Rollback: compatible with 6.0.0 application state, catalog and configuration.

[6.1.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v6.1.0

## [6.0.0] - 2026-11-19

### Changed

- **Breaking:** the drive becomes writable beyond `wiki/`: writers edit `output/` in place and writers and contributors add sources to `raw/`, which are filed and ingested automatically. Drive views use a new layout that 5.4.0 cannot read, so this release is forward-only (#108).

### Added

- Submit new `raw/` files and folders from managed Git copies with `wiki sync` after a configurable quiet period.
  Folders dropped inside accepted folders keep that parent. Sync checks the file contents for stability and reports waiting and skipped drops (#109).
- Use `wiki status --wait` to observe a job. It retries transient errors and exits `4` when status is unavailable (#109).
- Let writers publish private `output/` edits and contributors add placement-aware `raw/` drops without modifying accepted originals. Show drop progress, duplicates and daily limits in the drive status page and CLI; generate read-only guides for personal and hosted views (#108).

### Fixed

- Refile works in wikis whose `output/` or `wiki/` folder has no tracked files. Git 2.47 refused the empty pathspec and every such refile failed (#106).
- Refuse local commits that change accepted originals or references during managed sync.
  Read-only copies preserve local changes and stop if upstream removes an accepted original with local edits (#109).
- Report failed drop jobs with their IDs. A changed drop can be submitted after a failed job or an unconfirmed submission with no job (#109).
- Refuse Git LFS pointers submitted as original files (#109).
- Publish drive page edits when a writer and an upstream commit both delete the last file in `output/` (#108).

### Upgrade

- Action required: Before upgrading from 5.4.0, take and verify the protected recovery point. For SMB, install `drive-agent/3` with `jq` and Samba JSON lock reporting. Mount the agent's report directory read-only in Wiki Hub. Raw intake and binary output publication wait while `drive-agent/2` is in use. The catalog adds the sync bundle name and drive intake records automatically.
- Rollback: forward-only. Wiki Hub 5.4.0 cannot read 6.0 drive views. Fix forward or restore the pre-upgrade recovery point. See [Recover after a drive upgrade](docs/drive.md#recover-after-a-drive-upgrade).

[6.0.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v6.0.0

## [5.4.0] - 2026-11-19

### Added

- File ingested originals automatically or in the exact `raw/` folder you choose with `wiki contribute --to`, the web form, the HTTP API, or MCP `wiki_ingest`. Job status shows the accepted path and explains any fallback to `raw/unfiled/` (#107).
- Track every original covered by an ingest job even after its filing path changes (#106).
- Move originals and bundles with `wiki refile`, the HTTP API, or MCP `wiki_refile`. The move updates Markdown citations and exact paths in other UTF-8 wiki and output files in one attributed commit (#106).

### Fixed

- Detect same-size drive writes when an editor restores the modification time. Filter junk from intake and drive publication, and honor each wiki's accepted ignore rules (#106).
- Hide shell junk and thumbnail caches in the example Samba `[wikis]` share while keeping the generated `desktop.ini` readable for Explorer labels (#106).
- Return complete global search results during index rebuilds. Searches and page listings share three readers, and permanent deletion waits for index workers to finish (#102).

### Upgrade

- Action required: Deploy an external ingest worker that advertises `filing-v1` on `/health` to enable automatic filing. Until then, automatic ingests go to `raw/unfiled/`. Exact placement works with either worker. Wiki Hub updates the catalog automatically and rebuilds each drive view once.
- Rollback: compatible with 5.3.0 catalog and configuration. Let outstanding exact-placement upload links expire first, because 5.3.0 ignores their folders. It preserves the new job columns but does not read the source manifests. Skip reference backfill after rollback to avoid duplicate references. Use the `reference/<job>.txt` cited by the page to read the extracted text for a filed original.

[5.4.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v5.4.0

## [5.3.0] - 2026-11-16

### Added

- Publish a CLI reference checked against actual command declarations, keeping unextracted interfaces explicitly outside that coverage (76c09bc).

### Fixed

- Bound concurrent wiki searches through indexing, matching and fallback, and build ranked snippets from one document body at a time to reduce peak memory without changing results or permissions (#67).

- Keep catalogue and other HTTP requests responsive during ingestion by hashing preserved originals and references in bounded chunks off the event loop, with the same post-model integrity checks (#67).

### Upgrade

- Action required: none.
- Rollback: compatible with 5.2.0 application state and configuration.

[5.3.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v5.3.0

## [5.2.0] - 2026-11-15

### Added

- Give every active person without an owned wiki one private General wiki on browser sign-in or their next visit to My wikis. Retain the once-only decision across concurrent sign-ins, restarts, archive, deletion and ownership changes, without implicit sharing (#99).

### Fixed

- Require the backend to confirm private repository storage before initializing wiki content; unexpected public or unconfirmed replies remain inspectable without provisioning replay (#99).

- Keep browser sign-in usable when starter provisioning encounters backend errors, malformed replies or connection timeouts. Show incomplete setup, preserve uncertain creation attempts for inspection or retirement, and never replay uncertain provisioning automatically (#99).

- Retain known ownership and creation attempts at startup and during creation or completed transfers, preserving their onboarding decisions even if 5.1.0 purges the original history after rollback (#99).

### Upgrade

- Action required: none when upgrading from 5.1.0; the catalog gains a durable onboarding receipt table. Keep it in backups to preserve once-only decisions. Ownership facts created and erased entirely under an older release before 5.2.0 observes them cannot be reconstructed; otherwise empty accounts may receive a starter. Earlier installations must also complete the 5.0.0 upgrade requirements.
- Rollback: compatible with 5.1.0 application state and configuration. The older version preserves onboarding receipts and existing ownership, shares and creation recovery, and stops automatic onboarding until upgraded again.

[5.2.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v5.2.0

## [5.1.0] - 2026-11-15

### Added

- Let every active signed-in person create a private wiki they own from My wikis or the CLI/API. Creation stays unavailable to agents; only the instance operator can create for another person (#98).

### Fixed

- Extract PDF page text with bounded PDFium rendering and Tesseract instead of rebuilding a searchable PDF. Retain unmodified PDF text-layer evidence beside separately labelled OCR, preserve table spacing, and report converter failures per page without losing successful pages. Text-layer visibility remains unverified (#92).
- Keep mixed-page raster attribution unverified when full-page OCR cannot establish which image supplied text. OCR errors in native headings cannot make an unread raster count as extracted.

### Upgrade

- Action required: none when upgrading from 5.0.0; existing wiki ownership and shares are preserved. Every active human account can now create private wikis. Earlier installations must also complete the 5.0.0 upgrade requirements.
- Rollback: compatible with 5.0.0 application state and configuration; reverting restores instance-owner-only creation. Keep all newly created wikis and their existing ownership and shares.

## [5.0.0] - 2026-11-13

### Security

- Recheck current ownership and full epoch read/copy access before session controls, output and duplicate results, and separately fence publication with current write access (#94).
- Commit conservative wiki exposure scope before materialization and preserve mixed-origin buffers privately after fresh writer closure; give replacement epochs clean source projections and empty conversations (#94).

### Added

- Add authenticated browser conversation controls with incremental inert output, cancellation, retained IDs, honest interrupted/uncertain states and explicit retry without automatic prompt replay (#94).
- Add MCP tools `wiki_session_conversation`, `wiki_session_status`, `wiki_session_submit`, `wiki_session_events` and `wiki_session_cancel`, with equivalent REST endpoints and `wiki session conversation|status|submit|events|cancel` commands requiring preserved request IDs (#94).

### Removed

- **Breaking:** remove `wiki session connect`, hosted native login/proof endpoints, connection observations and Claude attach links; use authenticated Hub conversation controls with trusted shared inference instead (#94).

### Fixed

- Clear protected browser output and discard late responses after logout, session expiry, suspension or access loss (#94).

### Upgrade

- Action required: keep hosted admission disabled until the matching revision-5 runtime/broker, guard receipt `/2`, separate readiness, hard quota storage and protected admission/evidence mounts are qualified; replace `WORKSPACE_CONNECTIONS_DIR` with `WIKI_WORKSPACE_ADMISSION_DIR`, `WIKI_WORKSPACE_READINESS_DIR` and `WIKI_WORKSPACE_BROKER_SOCKET`; preprovision runtime project roots and qualify the quiesced `wiki-hub-hosted-state` capture/restore policy, including nested storage, retained homes, original buffers and broker/proxy state. Refresh MCP tool catalogs.
- Rollback: incompatible with 4.3.0 hosted storage and native-login control semantics; keep admission disabled, preserve originals and fix forward using the qualified recovery adapter. Existing cold application backups alone do not qualify the new storage layout.

[5.0.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v5.0.0

## [4.3.0] - 2026-11-12

### Added

- Extract HEIC/HEIF photo originals with a pinned decoder, primary-image OCR and oriented visual evidence (JPEG, or PNG when the photo has transparency). HEVC-coded photos up to 50 MP (current iPhones save 24 or 48 MP) are OCR'd at up to the existing 20 MP image limit, with visuals at most 2400 pixels on the longest edge; NCLX-only Display P3 photos are tagged as such; AVIF and other non-HEVC HEIF payloads stay unsupported (#88).

### Fixed

- Retain PDF text layers when the OCR tool fails, and report unread raster regions and empty pages accurately (#86).
- Extract the primary frame of MPO phone JPEGs and record that additional frames were not read (#87).

### Upgrade

- Action required: none. Rerun a reference backfill per wiki to extract HEIC, MPO and OCR-failed PDF originals that earlier passes reported as failed.
- Rollback: compatible with 4.2.1; the state schema and configuration are unchanged, and published references remain ordinary files.

[4.3.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.3.0

## [4.2.1] - 2026-11-12

### Fixed

- OCR oversized PDF pages through the existing bounded raster path, including text-only reference extraction. Estimate image pages at their effective resolution, retain large-page visuals when supplied, and distinguish skipped OCR from unreadable OCR output (#84).
- Report originals larger than the extraction service input limit as oversized instead of as an invalid extraction result.
- Accept XLSX workbooks that declare locale variants of built-in number formats (for example accounting format 43), as Excel writes them; duplicate declarations are still rejected.

### Upgrade

- Action required: none.
- Rollback: compatible with 4.2.0; the state schema and configuration are unchanged.

[4.2.1]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.2.1

## [4.2.0] - 2026-11-12

### Added

- Let Managers backfill missing extracted source text through maintenance (`backfill_references`). Each uncovered original is extracted by the existing bounded extractor and published as its own reference with accounting; failures are reported per file, interrupted runs resume without repeating accepted extractions, and pending Drive or workspace edits publish between files (#81).

### Fixed

- Direct raw-source reads to their matching extracted reference, report that no extracted text exists yet, or report a missing path. Clarify that search reports `match` in results and does not accept it as an argument (#81).

### Upgrade

- Action required: none. Run a backfill per wiki after deployment to create missing references.
- Rollback: compatible with 4.1.4 once no backfill is running; the state schema is unchanged, and published references remain ordinary files.

[4.2.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.2.0

## [4.1.4] - 2026-11-11

### Fixed

- Extract PDFs that contain inline images; their resolution was misread and the whole source failed with "could not read the input" (#78).

### Upgrade

- Action required: none.
- Rollback: compatible with 4.1.3; only extraction of PDFs with inline images differs.

[4.1.4]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.1.4

## [4.1.3] - 2026-11-11

### Fixed

- Extract digitally signed PDFs without altering the preserved original, explicitly noting that signatures were not verified. Bound OCR rasterisation and supply large-format drawings as page images for visual interpretation while retaining their text layers (#78).

### Upgrade

- Action required: none.
- Rollback: compatible with 4.1.2; only extraction of signed PDFs and large pages differs.

[4.1.3]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.1.3

## [4.1.2] - 2026-11-11

### Fixed

- Accept MCP sources up to the configured upload limit even when their base64 encoding exceeds the transport's default 4 MiB request limit. Requests stay bounded and decoded sources are still validated (#75).

### Upgrade

- Action required: none.
- Rollback: compatible with 4.1.1; only the MCP request-body limit differs.

[4.1.2]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.1.2

## [4.1.1] - 2026-11-07

### Fixed

- Explain why a model run failed and when to retry: each provider's usage limit with its reset time when known, timeouts, refused sign-in and network refusals, instead of a generic failure. Operator logs record the outcome of each attempt (#72).

### Upgrade

- Action required: none.
- Rollback: compatible with 4.1.0; only job error text differs.

[4.1.1]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.1.1

## [4.1.0] - 2026-11-06

### Changed

- Show the application version and source revision in the page footer, health response, native MCP identity and logs (#57).

### Added

- Let MCP clients upload local files through 15-minute scoped links, with current-access checks, original-byte preservation and submission replay (#68).

### Fixed

- Bound concurrent search fetches across requests so overlapping searches cannot start unbounded Git helpers (#67).
- Tell callers to inspect interrupted jobs and use a new submission ID to run ingestion or maintenance again (#69).
- Attribute extraction-worker diagnostics and preserve Rich capture, console styles and native error handling in identity logs (#57).

### Upgrade

- Action required: restart the Hub and extractor together. The additive upload-link table preserves existing catalog rows. Upgrades from 3.x must first satisfy the 4.0.0 recovery, copied-state, storage ownership and private extractor requirements; hosted sessions remain disabled until their separate activation checks pass.
- Rollback: compatible with 4.0.0 catalog readers and writers, verified on synthetic copied state by `make rollback-check`. Upload endpoints are unavailable on 4.0.0. Downgrades to 3.x retain the incompatible recovery boundary documented for 4.0.0.

[4.1.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.1.0

## [4.0.0] - 2026-11-05

_Upgrade requires a consistent recovery point, storage ownership verification and a separate extraction service._

### Security

- Record Drive roots, retained worktrees, previews and converter scratch before exposure, and retain cleanup obligations until original storage removal is confirmed (c5ad1ac, 10f5cfb, 6b7c5ed).
- Keep permanent repository deletion pending when the backend cannot bind deletion to the recorded repository identity and prove physical cleanup (#55).
- Run source parsing in a separate memory-capped `wiki-extractor` service so parser or OCR overload cannot terminate the API or unrelated jobs; retain original sources and wait for descendant and scratch cleanup (#65).

### Changed

- **Breaking:** require `WIKI_EXTRACTION_URL` and a private, separately limited `wiki-extractor` service using the same image and upload limit as the API; there is no in-process parser fallback (#65).
- **Breaking:** move removed wikis to sealed 30-day Trash, preserve permanent short-name reservations and retained cleanup obligations, and use fix-forward recovery instead of an image-only downgrade (#49).
- Start browser sign-in automatically, return to the requested local page and keep sign-out effective across old tabs and overlapping navigation (#58).
- Let human Managers change preferred short names with versioned comparison while historical aliases retain canonical identity and current access checks (#54).

### Added

- Add hosted sessions through `wiki session`, REST and `wiki_session_open`, `wiki_session_list`, `wiki_session_stop` and `wiki_session_resume`, with owner-bound authority, isolated edit buffers and confirmed closure; leave hosted sessions disabled by default (78ac2ae).
- Expose inspection and retirement of incomplete wiki creation attempts without reusing reserved names (3d648cf).

### Fixed

- Accept ordinary slash prose in model output while still rejecting missing evidence citations, including complete HTML5 fragments and dated or versioned source names (#61).
- Recover interrupted final-session stop delivery through explicit retries, reconciliation and restart without extending running authority or blocking another person's revocation (ec537f0, 7471081).
- Restore parked unpublished pages and deletions against their saved merge base after stop and resume, including recovery from a transient parking failure (4250fba, 2094975).
- Normalize surrounding sign-in code whitespace before consuming a challenge and leave blank submissions retryable (4250fba).
- Let successful `drive-agent/2` application confirm unrelated accounts while a revoked SMB session remains pending on its own account (4250fba).
- Keep retiring epochs in `wiki-hub.runtime-desired/2` until closure is confirmed, then acknowledge them without extending expired authority (4250fba).

### Upgrade

- Action required: capture and verify a consistent recovery point covering catalog/name history, worktree ownership, Drive roots and retained buffers; rehearse upgrade on copied state and verify existing Drive ownership before startup. Add the private extractor service and `WIKI_EXTRACTION_URL`. Pin `drive-agent/2`; upgrade Hub and the hosted runtime together before enabling hosted sessions, and retain all native-account, process/expiry, image and file-server activation gates. Inspect historical anonymous temporary retention separately.
- Rollback: incompatible with 3.0.0 image-only downgrade because older writers do not preserve the new lifecycle, permanent-name and storage ownership rules. Fix forward; any exceptional recovery must restore consistent application and file-server state while preserving later restrictions, reservations and unpublished edits.

[4.0.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v4.0.0

## [3.0.0] - 2026-11-02

### Security

- Keep Explorer labels literal by quoting folder metadata and neutralizing leading resource markers before viewer-relative collision handling; preserve catalog titles and stable paths (#53).

### Changed

- **Breaking:** seal archived content from everyone, including owners and agents, throughout archive and reopen transitions; reopen a wiki before reading, searching or syncing it (#50).
- Hide archived wikis from agents' catalogs and effective access while retaining human metadata and Manager controls (#50).

### Fixed

- Show explicit Archive, Reopen and retry actions with accessible confirmation, live interrupted-ingest counts and truthful setup/import/transition labels (#48).
- Preserve literal wiki titles in generated Markdown headings, including legacy, nested and setext headings, without changing stable short names (#51).
- Decode spreadsheet escape tokens within each rich-text element before joining runs, preserving literal token-shaped rich text and original workbook bytes (#52).
- Report unread PDF raster regions as unsupported when OCR contributes no words beyond the digital layer (#30).

### Upgrade

- Action required: preserve and verify a fresh complete pre-migration recovery point before first startup. Startup revokes archived Git credentials and withdraws Drive views before serving; unavailable backends hold readiness. Preserve unpublished edits and uncertain jobs without automatic retry. Use the containing clients and refresh Explorer labels through normal materialization. Physical acceptance remains separate.
- Rollback: fix forward to preserve the archive seal and label security correction. Older2.0 restores readable archives; pre2.0 grant writers also fail against the migrated9-to12-column access_operations table. No generic image-only downgrade is qualified; consistent prior-state recovery remains a separate guarded operation.

[3.0.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v3.0.0

## [2.0.0] - 2026-11-02

_Security: releases through 1.4.0 could lose hidden managed-copy edits or trust worker-authored failed-extraction accounting; preserve local edits and fix forward._

### Security

- Preserve held local edits by refusing managed synchronization when assume-unchanged or skip-worktree index flags can hide them, before staging, fetching or renewing credentials (#47).
- Read failed-job extraction accounting only from application-owned retained state outside the worker workspace; preserve legacy workspace evidence for inspection without treating it as trusted accounting (#46).

### Changed

- **Breaking:** apply the catalog migration for title-rename activity; older images cannot safely write grants against the expanded catalog, so use fix-forward recovery or a consistent pre-migration recovery point instead of an image-only downgrade (#44).

### Added

- Add viewer-relative wiki labels to web, MCP, Drive and inbox listings while keeping short names, folder paths and authority stable (#44).
- Add guarded title renaming through `wiki rename`, `PATCH /api/wikis/{slug}` and web controls, with an optional attributed index-heading update and durable publication recovery (#44).

### Fixed

- Reject incomplete MIME containers, unknown transfer encodings and unsupported encoded message wrappers instead of reporting successful extraction; retain declared encoding semantics and distinguish bitmap headers from ordinary text (#40).
- Publish complete private CLI submission records atomically, keeping interrupted local writes retryable with the same submission ID (#45).
- Return a content error for noninteger read bounds, including falsey values (#45).

### Upgrade

- Action required: retain and verify a complete pre-migration recovery point before first startup; the catalog migration runs automatically. Update managed-copy clients and resolve hidden index flags explicitly before retrying synchronization. Previously failed jobs remain retained without automatic model retry.
- Rollback: incompatible with 1.4.0 and older catalog writers after migration because rename activity expands `access_operations` from nine to twelve columns. Fix forward; a downgrade requires the matching image and a consistent pre-migration recovery point, with managed agent Git credentials revoked before a 1.0.0 rollback.

[2.0.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v2.0.0

## [1.4.0] - 2026-11-02

_Security: releases through 1.3.0 could confirm Drive revocation while an authenticated SMB session retained access; keep revocation pending until the client closes its session._

### Security

- Confirm Drive revocation only after a fresh successful file-server observation proves both account and sessions absent; remove process-wide SMB termination, block new authentication, and retain visible pending status while a session remains open (#39).
- Identify Windows Drive devices by persisted IDs and block replacement during failed or pending cleanup, preserving healthy mappings when an older device has no local record (#35).

### Added

- Add `python -m wiki_hub.capacity` for bounded synthetic retrieval measurements with explicit workloads and optional limits; report `not_evaluated` when limits are absent and make no operating-capacity claim (#41).

### Fixed

- Preserve managed Git copy edits by refusing inherited conflict-side/custom/union merge policies, disabling automatic stash and rerere replay, and checking merge completion before push or success; retain normal Git/LFS transfers (#43).
- Restore keyboard focus and accurate search status after sharing changes, and describe dialog controls for assistive technology (#5).
- Reject reserved and malformed human owners before registering a workload agent, so a refused registration leaves its client available for a valid owner (#34).
- Attempt every independent Windows Drive cleanup step and report failed or pending revocation instead of claiming a completed disconnect; refresh credential handling in an already-open PowerShell session (#35).
- Preserve supported email attachments without filenames and decode declared text charsets strictly; retain explicit text headers and report invalid encodings instead of replacing evidence (#36, #40).
- Preserve XLSX stored values, number formats, formulas and saved caches as separate evidence without recalculating formulas or guessing display values (#29).
- Account for MIME parts, PDF pages and images through one bounded extraction registry and submission deadline; preserve original bytes, fail on incomplete extraction and retain access-controlled failed-job accounting across restarts (#40).
- Use the same SQLite FTS matching and ranking for indexed and in-memory fallback search, preserve matching line passages with bounded work, and return per-wiki `search_modes`; report accepted-content read failures instead of partial results (#37).

### Upgrade

- Action required: use the updated Windows helper for repairs and cleanup. If an older connection has no persisted device ID, review and revoke its exact device in Wiki Hub before replacing it. Close revoked SMB sessions on the client before expecting confirmation; no automatic process termination is attempted. Existing registrations, grants and credentials are unchanged; inspect previously invalid workload ownership explicitly.
- Rollback: compatible with 1.3.0 state, but downgrading restores permissive workload-owner validation and older Drive revocation behavior. Preserve local device journals, retained originals and failed extraction accounting; complete security remediation by fixing forward.

[1.4.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v1.4.0

## [1.3.0] - 2026-11-02

_Versions 1.1.0 and 1.2.0 were not published; this release includes their changes._

### Security

- Revoke managed agent Git credentials before completing agent revocation, sharing changes, owner policy or account changes, archival and ownership transfers; retain pending access fences when a backend projection fails (#31).

### Added

- Add `wiki_undo_ingest` for conditional undo of the caller's completed ingest, preserving newer or merged changes and requiring current contribute access (#33).
- Add instruction-only wiki maintenance through `wiki_maintain` and the maintenance API, with retained submission receipts, source preservation and conditional undo; human writers and explicitly granted agents within their owner's write access can merge, rename and restructure accepted pages (#32).
- Add bounded maintenance context and complete supplied-page deletion to the bundled worker, while requiring changed Markdown citations to resolve before and after concurrent merges (#32).
- Allow registered agents to obtain separately attributed, read-only managed Git copies of explicitly shared wikis, capped by the owner's current access and local-copy policy; agent CLI clone and sync preserve local edits without publishing them (#31).

### Upgrade

- Action required: deploy a worker advertising `maintenance-v1` before using maintenance; older workers refuse these jobs before any model call. Reconnect MCP clients to discover `wiki_undo_ingest` and `wiki_maintain`. Agent copies are optional; native workloads retain their existing OAuth client and request read-only copy credentials through the API.
- Rollback: compatible with 1.0.0 catalog state after revoking every managed agent Git credential; earlier servers do not revoke them when an agent or its owner loses access. Downgrading removes newer maintenance, undo and agent-copy operations while preserving accepted Git history and retained receipts; inspect uncertain jobs rather than resubmitting with a new ID.


## [1.2.0] - 2026-11-02

### Added

- Submit instruction-only wiki maintenance through `wiki_maintain` and the maintenance API, with retained submission receipts, source preservation and conditional undo. Human writers and explicitly granted agents within their owner's write access can merge, rename and restructure accepted pages.
- The bundled worker supports bounded maintenance context and deletion of complete supplied pages; changed Markdown must keep resolving citations before and after concurrent merges.

### Upgrade

- Action required: deploy a worker advertising `maintenance-v1` before using maintenance. Older workers refuse these jobs before any model call; normal ingest is unchanged.
- Rollback: compatible with 1.1.0 state. Downgrading removes maintenance submission but preserves accepted Git history and existing job receipts. Inspect uncertain jobs rather than resubmitting with a new ID.

## [1.1.0] - 2026-11-01

### Added

- Expose conditional ingest undo through `wiki_undo_ingest`, with bounded job IDs and destructive-operation annotations. The caller must own the completed ingest and retain contribute access; newer or merged changes require manual review.

### Upgrade

- Action required: none. Keep the original and undo job receipts; inspect uncertain outcomes before taking another action.
- Rollback: compatible with 1.0.0 catalog state. Downgrading removes the MCP operation and preserves already accepted Git history.

## [1.0.0] - 2026-11-01

_Security: earlier releases could confuse wiki ownership with operator or storage identity; upgrade before importing or transferring ownership._

### Security

- **Breaking:** Separate each wiki's storage account from human owners; issue managed Git credentials only for the requesting person's current permissions. Use an explicit ownership transfer to repair existing ownership assignments (e71b16f).
- Deny API, MCP, Git credential and drive access while ownership changes or initial import policy are pending; revoke managed credentials and withdraw former-owner views before confirming a transfer (e03a297).

### Added

- Ingest modern Word, Excel and PowerPoint originals and email attachments with local MarkItDown conversion, retaining native evidence and describing conversion limits (42ddbfa).
- Add `wiki create --owner SUBJECT`, the create API's optional `owner`, `wiki transfer-owner` and `GET/POST /api/wikis/SLUG/ownership` for explicit provisioning and durable owner-authorized transfer without granting the operator content access (e71b16f).
- Add a guided Windows Drive installer download and browser approval flow, with permission diagnostics for SMB checks (78fa794).
- Add direct still-image extraction and bounded visual evidence for workers advertising `image-input-v1`, preserving inline email images, transparency, orientation and protected source provenance (44e1b09, 52eae78, 0f97661).

### Fixed

- Recover scanned PDF image regions even when the page has a digital text header, retaining page locators and original files (42ddbfa).
- Resolve complete Markdown and wiki-link evidence destinations independently of display aliases, including escaped table separators, embeds and anchors (4fdfd92, 4fdb040).
- Match short search terms at token boundaries and preserve numeric identifiers during fallback search (733943e, cdcd53b).
- Preserve original download bytes and local files on storage failures; isolate independent batch-sync probe failures and keep Drive cleanup retryable (67978c6, 946ea35, fb64381).
- Bound the serialized source/context payload and retain accepted history with unusual commit titles (75caca4, cb46163).
- Recover unconfirmed submissions by their retained identity under current grants without starting a second ingest (958de85).

### Upgrade

- Action required: preserve a consistent backup of catalog, Git/LFS, writable views, staging, parked pages, `retained/` and `drive-unpublished/` before startup. Install the declared Pillow dependency and MarkItDown Office extras; visual jobs require an image-capable endpoint and `WIKI_MODEL_SUPPORTS_IMAGES=true` for the bundled worker. Existing ownership is unchanged until explicitly transferred. Update private import helpers for the fenced initialization contract. No failed ingest is retried automatically.
- Rollback: incompatible with earlier permission handling after ownership or import-policy operations begin; older servers ignore pending ownership and initialization fences. Fix forward on 1.x and retain the complete pre-upgrade recovery point; do not restore obsolete grants or credentials.

## [0.19.1] - 2026-10-31

_No changes to the published package; qualify the exact synthetic drive-cleanup credential fixture for public export._

### Upgrade

- Action required: none.
- Rollback: compatible with 0.19.0; preserve all drive recovery data.

## [0.19.0] - 2026-10-31

_Yanked: public export qualification rejects a synthetic fixture; use 0.19.1._

### Fixed

- Admit only an ingest's incoming changes against its original accepted baseline, so unrelated accepted large or non-UTF-8 content does not block a small source. Keep path, mode, source-preservation and citation checks before publication (a187df5).
- Make ingestion prompts require direct source citations in generated overview prose, including `wiki/index.md`; links to cited detail pages do not substitute for the overview's own evidence (e3236d3).
- Preserve competing and late editor saves during drive page installation, access removal and view rebuilding, retaining unpublished files and held inodes for recovery instead of overwriting them (bf4f033).
- Attempt all independent cleanup steps after a failed Windows drive connection, even when mapping inspection or unmapping also fails, while preserving the original error (b18ad63).

### Upgrade

- Action required: before drive adoption, include writable views, staging, parked pages and `WIKI_DRIVE_DIR/retained/` with application base metadata and `drive-unpublished/` in consistent backups; stop SMB writes or snapshot all stores consistently. Keep retained files until editor handles are closed and needed saves are recovered. Upgrading does not retry failed ingests.
- Rollback: compatible with 0.18.2 catalog state; preserve the complete drive recovery data when rolling back, since older versions cannot resume retained-inode recovery.

## [0.18.2] - 2026-10-31

### Fixed

- Refresh source activity after an unconfirmed submission reply, including when an older activity request is still running. Keep the original receipt and draft until the submission is confirmed (78a3aa4).

### Upgrade

- Action required: none.
- Rollback: compatible with 0.18.1; no catalog schema changes.

## [0.18.1] - 2026-10-31

_No changes to the published package; correct standalone export qualification fixtures._

### Upgrade

- Action required: none.
- Rollback: compatible with 0.18.0.

## [0.18.0] - 2026-10-31

_Yanked: public export qualification rejects a synthetic fixture URL; use 0.18.1._

### Added

- Create a clean wiki from its title and optional purpose, with a generated short name under Advanced. Open its overview with a private-access explanation and separate sharing action (fe3fd37).
- Add a file or pasted text from the overview using the existing source-preserving pipeline. Show recent job outcomes and recover a lost submission reply without starting another ingest, preserving edited drafts and the submission identity through denied retries (8de3c7a).
- Keep the fictional example in optional overview Help instead of inserting example records into new collections. Existing collections are preserved (fe3fd37).

### Upgrade

- Action required: none. Existing example collections are not changed automatically.
- Rollback: compatible with 0.17.0; no catalog schema changes. New seed content and ingests remain ordinary Git history.

## [0.17.0] - 2026-10-31

### Added

- Replace the generic Agents list with an access overview showing each service's effective wiki roles, editable name and purpose, credential type and last observed use. Retain revoked registrations in collapsed history.
- Show observed apps signed in as the current person, with identity-provider authorization guidance. Record authenticated client IDs in new ingest jobs and accepted commits.
- Accept an originating client assertion from an authenticated trusted gateway; public caller headers cannot set attribution.

- Usage observations start after upgrade; earlier jobs retain unknown client attribution. Existing grants, workload bindings and revocations are preserved.

### Upgrade

- Action required: optionally set `WIKI_AUTHORIZED_APPS_URL` to the provider's app authorization page. Gateways should overwrite `X-Wiki-Client` from the verified client claim alongside `X-Wiki-Subject`.
- Rollback: compatible with 0.16.3. Added catalog columns and the observation table may remain; older versions ignore them.

## [0.16.3] - 2026-10-31

_Releases 0.1.0–0.16.2 were not recorded here; see their tags._

### Fixed

- Keep browser and CLI sign-in available by rejecting their configured client IDs when registering workload agents (211ab4b).
- Recheck current wiki access when restoring the Share page through browser history (211ab4b).
- Preserve browser sessions during temporary identity-provider refresh failures so sign-in can be retried (999d061).
- Refresh known account names in Administration without replacing unsaved controls, and retain cached names during directory outages (bc8002d).
- Guide users to review and revoke agent or device credentials before replacing them when a registration reply is lost (784204b).
- Confirm sharing changes against current membership before showing success, and explain pending actions or unavailable status explicitly (784204b).

### Upgrade

- Action required: none.
- Rollback: compatible with 0.16.2.

[0.16.3]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v0.16.3

[0.17.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v0.17.0

[0.18.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v0.18.0

[0.18.1]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v0.18.1

[0.18.2]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v0.18.2

[0.19.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v0.19.0

[0.19.1]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v0.19.1

[1.0.0]: https://github.com/benjamin-di/wiki-hub-server/releases/tag/v1.0.0
