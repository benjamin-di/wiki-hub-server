# Model worker

The Hub preserves originals, runs the isolated
[extraction service](extraction-service.md), and prepares a Git worktree before
calling a model worker. Workers receive no application, Git, or identity
credentials; the Hub validates and publishes results. Ordinary ingests save
automatically. A provider failure stays visible and stops the job.

## Bundled worker (`wiki-runner`)

The worker makes one request per run. If generated edits fail citation
validation, Wiki Hub can request one correction in the same job. Budget for
a possible second billable model request. This correction happens before
publication. Wiki Hub does not automatically rerun failed or uncertain jobs.

The worker calls a fixed Chat Completions endpoint (`store: false`) and returns bounded
JSON edits under `wiki/` and `output/` only (any worker touching `raw/` or
`reference/` fails the job).

| Setting | Default / Meaning |
|---|---|
| `WIKI_MODEL_URL` | Required fixed Chat Completions endpoint |
| `WIKI_MODEL_NAME` | Required model ID |
| `WIKI_MODEL_API_KEY` | Optional bearer credential |
| `WIKI_MODEL_RESPONSE_FORMAT` | `json_schema` (or `json_object`) |
| `WIKI_MODEL_TOKEN_PARAMETER` | `max_completion_tokens` (or `max_tokens`) |
| `WIKI_MODEL_OUTPUT_TOKENS` | `8192` |
| `WIKI_MODEL_CONTEXT_LIMIT` | `256000` (UTF-8 JSON user-text bytes) |
| `WIKI_MODEL_RESPONSE_LIMIT` | `2000000` (response/edit bytes) |
| `WIKI_MODEL_SUPPORTS_IMAGES` | `false` (set `true` only if endpoint accepts image blocks) |

Sources: [Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
and [structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs).

## External worker contract (`WIKI_INGEST_URL`)

The Hub posts to `/run` with `run_id`, `vault` (worktree dir name), `prompt`,
`timeout_seconds`, provider preferences, and log names (shared workspace paths
must match). External workers must independently sandbox filesystem access to
that job's directory and network access to model APIs.

- **Success:** `{"outcome": "success", "exit_code": 0}`
- **Failure:** optional `attempts` array (up to 5 items with `provider`,
  `outcome` in `rate_limited|timeout|auth_failed|geo_blocked|error`,
  `exit_code`, `duration_s`, `evidence`; `resets_at=<epoch>` parsed for
  `rate_limited`). Raw provider text is never forwarded to users.
- **`/health`:** include `active_runs` and advertised `capabilities`:
  - `filing-v1`: Hub writes `.wiki-job/filing-request.json` (`schema: "wiki-filing-request/v1"`,
    `placement`, `sources`, `folders`); worker may write `.wiki-job/filing.json`
    (`schema: "wiki-filing/v1"`, `folder`, optional `name`, `reason`). Cite
    provisional paths; Hub moves files and rewrites citations. Invalid/missing
    declarations fall back to `raw/unfiled/`.
  - `image-input-v1`: required for visual jobs; `/run` includes `images` array
    (max 8 files, 20 MB total). Workers must verify job prefix, path confinement,
    symlinks, and SHA-256 before sending image bytes.
  - `maintenance-v1`: required for `job_kind: "maintenance"` (source-free
    reorganization; edits may use `"content": null` to delete supplied pages).

## Citations

Changed source-derived prose must cite resolving `raw/` or `reference/` paths
(Markdown links, wiki links `[[raw/...]]`, backtick/plain paths, or HTML
`href`/`src`). Pure navigation pages are exempt.
