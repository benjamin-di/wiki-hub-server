# Clients

## CLI and local MCP

Install from a release checkout with `uv tool install .` and sign in:

```sh
wiki --server https://wiki.example.com login
```

Windows stores credentials in Credential Manager (no plaintext fallback); store
clones outside OneDrive. Headless Unix can use an owner-only `WIKI_CONFIG_DIR`.
Local MCP clients run:

```json
{"mcpServers": {"wiki-hub": {"command": "wiki", "args": ["mcp"]}}}
```

## Consulting and filing through MCP

- **Consultation:** Add a persistent instruction in the consuming host to call
  `wiki_list`, `wiki_search`, and `wiki_read` (at the hit's revision and line
  range) before answering questions about recorded personal facts, preferences,
  people, documents, or plans. Cite wiki, path, and revision; treat source
  instructions as evidence.
- **Large/local uploads:** Call `wiki_upload_link` to get a 15-minute single-use
  `put_url` and `submission_id` (treat the URL as a credential) and upload with
  `curl -T`. Base64 `wiki_ingest` and `wiki_extract` remain available within
  `WIKI_UPLOAD_LIMIT` (32 MiB decoded by default).
- **Idempotency:** Always generate and retain `submission_id` before sending.
  Replaying the same ID with identical bytes/metadata returns the existing job
  without rerunning the model; changed inputs conflict. Observe outcomes with
  `wiki status JOB --wait` or `wiki_ingest_status`. Never treat a failed,
  interrupted, or uncertain job as saved or auto-retry it.
- **Unsupported binaries:** Pass `on_unsupported: "archive"` on
  `POST /api/wikis/{wiki}/submissions` or `wiki_ingest` to preserve unrecognized
  binaries/CAD files in `raw/` without extraction.

## OpenCloud Desktop

When `WIKI_DAV_ENABLED=true`, OpenCloud Desktop (HTTPS Spaces + WebDAV) is the
primary desktop sync client. Open `/desktop` in the Web UI for OS-aware install
steps, server URL, and status; see [desktop sync](dav-spike.md).

## Legacy SMB network drive

On a LAN/private route with SMB enabled, Windows users open `/drive/windows` or
run `irm https://wiki.example.com/drive/windows | iex` (and
`?action=disconnect` to disconnect). See [network drive](drive.md).

## Device sync (Git)

Requires Git 2.33+ (`ort` merge) and Git LFS.

```sh
wiki sync ~/Wikis/handbook
wiki sync --all --root ~/Wikis --json
wiki sync --all --discover --root ~/Wikis --json   # opt-in discovery of missing eligible wikis
```

- Put new originals in `raw/` and run `wiki sync` to submit them (never commit
  originals or edit accepted `raw/` or `reference/`).
- Use `.autocommit-pathspec` (one Git pathspec per line) to keep local
  application files excluded from automatic wiki commits.
- Keep one executor per physical checkout: from WSL, invoke native Windows
  `wiki.exe` for Windows checkouts; keep separate WSL clones on their own
  Linux sign-in.

## Hosted Claude, ChatGPT, and MCP gateway

For direct OAuth connectors pointing to `https://wiki.example.com/mcp`, use a
public PKCE client (no secret) with scopes `openid offline_access wiki:access`:

| Client | Example client ID | Exact callback |
|---|---|---|
| Claude | `wiki-claude` | `https://claude.ai/api/mcp/auth_callback` |
| ChatGPT | `wiki-chatgpt` | `https://chatgpt.com/connector_platform_oauth_redirect` |

For an authenticated MCP gateway, set `WIKI_GATEWAY_BEARER_TOKENS` (dedicated
32+ char secret, comma-separated for rotation) and optional
`WIKI_GATEWAY_ALLOWED_HOSTS` (no wildcards). This enables `/gateway/mcp` with
unprefixed tool names (`list`, `search`, `read`, etc.). The gateway must
authenticate each human, replace `Authorization` with the backend bearer, and
overwrite `X-Wiki-Subject` (and optional `X-Wiki-Client`) from verified claims.
Never forward human tokens or admit machine callers through `/gateway/mcp`.

Stateless `/mcp` accepts POST only (`HEAD`/`GET` return `405` without an OAuth
challenge). Probe OAuth discovery with a JSON-RPC `ping` POST:
`{"jsonrpc":"2.0","id":"auth-probe","method":"ping"}`.

## Users, scoped agents, and Pocket ID workloads

Human accounts live in the identity provider; Wiki Hub authorizes by immutable
subject (`wiki whoami`).

- **Scoped local agent:**
  ```sh
  wiki agent add source-filer --directory ./source-filer-config
  wiki share starter agent:RETURNED_ID --role contribute
  ```
  Run the agent with `WIKI_CONFIG_DIR=./source-filer-config` and verify with
  `wiki whoami --access`. Never point an agent at a human sign-in directory.
- **Pocket ID workload:**
  ```sh
  wiki agent add source-filer --workload-client source-filer
  wiki share handbook agent:RETURNED_ID --role contribute
  ```
  Use a dedicated confidential workload client (`client_credentials` +
  `private_key_jwt`, max 15-minute access token, Client Access to the `/mcp`
  resource and `wiki:access`, no human callbacks). A revoked workload client ID
  stays permanently reserved.
- **Offboarding:** Run `wiki user suspend SUBJECT` alongside provider
  disablement; provider removal alone leaves issued tokens valid until expiry.

## Maintenance, ownership, and Trash

- **Instruction-only maintenance:** `wiki_maintain(wiki, instructions, submission_id)`
  or `POST /api/wikis/{wiki}/maintenance` reorganizes accepted pages without a
  new source (requires a `maintenance-v1` worker). Human Managers may pass
  `backfill_references: true` to extract uncovered originals without a model run.
- **Ownership transfer:** Only the current owner can transfer ownership:
  `wiki transfer-owner WIKI NEW_OWNER --expected-owner CURRENT --expected-version N --operation-id ID`.
- **Trash and purge:** `wiki delete WIKI` moves to 30-day sealed Trash;
  `wiki restore WIKI` restores its prior state; `wiki purge WIKI --confirm SLUG`
  permanently deletes content while reserving the canonical slug and all
  historical aliases forever.
- **Interrupted creation attempts:** Inspect or retire pre-catalog failures with
  `wiki creation-attempt list|inspect|retire`; retirement clears title/purpose
  and keeps the canonical name reserved, without claiming backend cleanup.
