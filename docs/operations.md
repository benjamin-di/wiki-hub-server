# Operations and recovery

Run one application worker. SQLite records accepted revisions and marks
unfinished jobs `interrupted` on restart; inspect failed/uncertain jobs before
resubmitting (never auto-rerun model work).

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
