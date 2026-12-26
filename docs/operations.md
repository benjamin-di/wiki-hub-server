# Operations and recovery

Run one application worker. SQLite records accepted revisions and marks
unfinished jobs `interrupted` on restart; inspect failed/uncertain jobs before
resubmitting (never auto-rerun model work).

## How the services fit together

```mermaid
flowchart LR
    Clients[Browser, CLI and MCP clients] --> Hub[Wiki Hub]
    Identity[Identity provider] --> Hub
    Hub --> Git[Forgejo and Git LFS]
    Hub --> Extractor[Document extraction]
    Hub --> Worker[Model worker]
    Worker --> Model[Configured model endpoint]
```

## Server configuration

The server requires `WIKI_PUBLIC_URL`, `OIDC_ISSUER`, `WIKI_OIDC_CLIENT_ID`,
`WIKI_OWNER_SUBJECT`, `FORGEJO_URL`, `FORGEJO_PUBLIC_URL`, `FORGEJO_USERNAME`,
`FORGEJO_PASSWORD`, `WIKI_INGEST_URL`, and `WIKI_EXTRACTION_URL`. `OIDC_JWKS_URL` may point to the provider's
internal key endpoint. Token issuer and audience checks still use the public URLs.
`WIKI_STATE_DIR` and `WIKI_WORKSPACE_DIR` contain persistent state and working copies.
The server serializes imports within each wiki.
Source parsing requires a separately capped [extraction service](extraction-service.md).
The optional [document reader](reader.md) (`wiki-reader`) takes `WIKI_READER_EXTRACTION_URL`,
`WIKI_READER_MODEL_BASE_URL`, `WIKI_READER_MODEL` (required), `WIKI_READER_MODEL_KEY_FILE`
(optional API key file), `WIKI_READER_TOKENS_FILE` (caller tokens),
`WIKI_READER_MAX_INFLIGHT` (default `2`) and `WIKI_READER_PORT` (default `8300`).

The optional [similarity service](search.md#search-by-meaning) (`wiki-embedder`) takes
`WIKI_EMBEDDER_PORT` (default `8400`), `WIKI_EMBEDDER_THREADS` (default `4`) and
`WIKI_EMBEDDER_MODEL_DIR`. Point the server at it with `WIKI_EMBEDDER_URL`.

`/health` reports process availability. It does not prove provider access or model
quality. After deployment, check login, Git/LFS, a real ingest, source-backed retrieval,
rollback and a populated restore separately. Interrupted jobs remain visible after a
restart. An indexing failure cannot undo an accepted Git commit.

API and MCP reads recheck access after waiting for repository work and
before returning content, including original-source downloads. People may keep
downloaded content. See [access and recovery](access.md).

## Backup and restore

Stop writes (application, Forgejo, and SMB if enabled) for a consistent
snapshot, restart services, then encrypt and copy off-site. Back up:

- `WIKI_STATE_DIR` (catalog DB, `worktree-ownership.db`, `drive-manifests/`,
  `drive-unpublished/`, `drive-storage-receipt.json`) — `indexes/` is a
  rebuildable FTS5 cache and may be omitted.
- `WIKI_WORKSPACE_DIR` (retained failed/uncertain worktrees).
- Forgejo config, database, repositories, and Git LFS store.
- Drive storage (`views/`, `parked/`, `staging/`, `retained/`, `inbox/`,
  `WIKI_DRIVE_CONTROL_DIR`, `/var/lib/samba`) if SMB drive is enabled.
- Identity provider separately if shared; a wiki restore must never stop or
  overwrite shared production identity.

**Restore verification:** Restore into isolated volumes on a private network.
Check SQLite integrity on disposable copies (preserving WAL), run `git fsck`,
verify LFS hashes/sizes, and test authenticated retrieval. Before reopening
access, reconcile suspensions, revoked agents, pending permission changes, and
permanent name reservations made since the snapshot—never allow a stale catalog
to reuse a previously reserved wiki name or revive revoked access.

## Upgrades and rollbacks

- Retain the exact prior image digest, config, and matching state snapshot.
  Rehearse schema changes on copied state; an image rollback does not roll back
  SQLite schema or data.
- `scripts/smoke-image.sh IMAGE SOURCE_REVISION VERSION` verifies embedded build
  identity and offline imports; verify live sign-in, known page, original
  download, controlled ingest, and grant revocation after deploy.
- `/health` checks process availability only, not backend or knowledge
  readiness. Do not invoke paid models from health probes.

## Reverse proxy and limits

- Default `WIKI_UPLOAD_LIMIT` is 32 MiB decoded; JSON/base64 ingest requests
  need `4 * ceil(WIKI_UPLOAD_LIMIT / 3) + 131072` bytes (44,870,316 bytes at
  default). Configure reverse-proxy body limits at least that high.
- Failed/interrupted worktrees are pruned by
  `WIKI_FAILED_WORKSPACE_RETENTION_SECONDS` (default `86400`) and
  `WIKI_MAX_RETAINED_WORKSPACES` (default `5`). Active, `uncertain`, locked, and
  Trash worktrees are never pruned.

## Purge and Forgejo 17 notes

Permanent deletion verifies the recorded immutable Forgejo repository ID before
`DELETE /repos/{owner}/{slug}` and confirms `GET /repositories/{id}` returns 404
before removing local state. Because Forgejo 17 commits metadata deletion before
physical LFS unlink, run `forgejo doctor check --run storage-lfs --fix` during
maintenance if physical LFS reclamation must be verified. See
`scripts/qualify-forgejo.py` for the disposable qualification harness.

## Citations and failed ingests

Every new or changed source-derived prose page (including `wiki/index.md`) needs
a direct local `raw/` or `reference/` citation; pure navigation lists are
exempt, and so is `wiki/index.md` when a wiki is reorganized. There is no failed-job republish operation—never push retained worktrees
directly or edit the job journal to bypass publication checks.
