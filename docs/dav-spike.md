# Desktop sync (Spaces + WebDAV)

Feature-flagged desktop VFS sync for `OpenCloud Desktop` / `ownCloud Desktop`
(Windows Cloud Files API / macOS FileProvider) over authenticated HTTPS.
Disabled by default; stores pending drops and blob hashes in `dav-spike.db`
inside `WIKI_STATE_DIR`.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `WIKI_DAV_ENABLED` | `false` | Mount WebFinger, OCS, LibreGraph, and `/dav/spaces/wikis` |
| `WIKI_DAV_OIDC_CLIENT_ID` | `""` | Dedicated desktop OIDC client ID (audience-isolated from MCP/REST) |
| `WIKI_DAV_OIDC_SCOPES` | `openid offline_access` (dedicated) / `+ wiki:access` (fallback) | Scopes advertised via WebFinger |

## Pocket ID setup

1. Register a public PKCE OIDC client (e.g. `OpenCloudDesktop`) with loopback
   callback `http://127.0.0.1` and refresh tokens enabled.
2. Set `WIKI_DAV_ENABLED=true` and `WIKI_DAV_OIDC_CLIENT_ID=<client-id>`.
3. Open `/desktop` in Wiki Hub for OS-aware install steps and connection status.

## Reverse-proxy maintenance survival

OpenCloud Desktop `v4.0.0` queries `GET /status.php` and
`GET /.well-known/webfinger` before refreshing its OAuth token. Three
consecutive `502`/`503` responses on either endpoint trigger automatic sign-out
and wipe the stored refresh token.

Configure the reverse proxy's `502`/`503`/`504` error handler to:

1. Return HTTP `200` (`application/json`, `Cache-Control: no-store`) on
   `GET /status.php` (`{"installed": true, "maintenance": true, ...}`) and exact
   desktop `GET /.well-known/webfinger` requests (bare and trailing-slash
   `resource` origins) so OAuth refresh still succeeds.
2. Return HTTP `503` (`Retry-After: 30`) on `/graph/*` and `/ocs/*`, and HTTP
   `503` with SabreDAV `ServiceUnavailable` XML
   (`<s:exception>Sabre\DAV\Exception\ServiceUnavailable</s:exception>`) on
   `/dav/*` and `/remote.php/*`.
3. Preserve raw `502`/`503`/`504` on `/health`, `/`, `/mcp`, `/api/*`, and
   unmatched discovery queries.

## Windows CFAPI note

Locally overwriting a read-only accepted `raw/` placeholder is blocked from
uploading on Windows OpenCloud Desktop `4.0.0.3642`. If in-place restoration
logs `Couldn't create placeholder info`, delete the modified local file and the
next sync restores the 0-byte placeholder.
