# Web interface

Wiki Hub serves its browser UI at `WIKI_PUBLIC_URL`, backed by the same control
plane and current grants as CLI, API, and MCP. Browser cookies authorize only
`/ui/api/*` (with Origin and CSRF checks), never `/api/*` or `/mcp`.

## Naming a wiki

Choose **Create wiki**, enter a title and optionally describe its purpose.
Two people can both use “Travel”. When someone shares a wiki with you, the list
shows who owns it.

Wiki Hub generates a permanent ID such as `travel-a83f91cd` for links and sync
folders. To choose your own ID, open **Advanced** before creating the wiki.
IDs and aliases must be unique across the entire Hub. A Manager can set an
optional alias in Settings. Changing the title or alias leaves the ID and folder
paths intact. Old aliases continue to work under current permissions. Deleting
a wiki permanently reserves its ID and aliases.

A Manager can also set a description in Settings: what the wiki covers, in up to
500 characters. It appears in **My wikis** and in the list assistants use to
choose a wiki. The purpose given at creation is its first value. Leave it empty
to show assistants the opening of the index page instead.

If the browser cannot confirm creation, check **My wikis** for a ready or
unfinished wiki and **Creation attempts** for interrupted setup before starting
again. A new request with a different ID can create a second wiki.

## Enable browser sign-in

Run the initializer and identity helper:

```sh
uv run python examples/initialize.py
docker compose --env-file .env -f examples/compose.yml run --rm identity-setup
```

Or configure another OIDC provider with a dedicated browser client:

| Setting | Purpose |
|---|---|
| `WIKI_WEB_CLIENT_ID` | Dedicated browser OIDC client (separate from CLI/MCP) |
| `WIKI_WEB_CLIENT_SECRET` | Confidential-client secret (omit for public PKCE) |
| `WIKI_WEB_SESSION_KEY` | At least 32 random chars for encrypting server-side sessions |
| `WIKI_AUTHORIZED_APPS_URL` | Optional link to the provider's self-service authorized-apps page |
| `SIGNIN_WINDOW_SUITE` | Optional JSON suite directory for the top-bar Apps switcher |

Register exact callback `WIKI_PUBLIC_URL/auth/callback` (S256 PKCE) and
optional back-channel logout `WIKI_PUBLIC_URL/auth/backchannel-logout`,
permitting `openid profile email offline_access wiki:access` for the `/mcp`
resource audience. When `SIGNIN_WINDOW_SUITE` is set, also permit `groups`
(used solely to filter switcher links, never for authorization). HTTPS is
required outside loopback.

## Pocket ID people directory (optional)

Do **not** give Wiki Hub a Pocket ID administrator key. To enable recipient
search before first login, point `WIKI_DIRECTORY_URL` and
`WIKI_DIRECTORY_API_KEY` at a dedicated read-only adapter authenticated via
`X-API-Key` exposing only:

- `GET /api/users?search=...` (`{"data": [...]}`)
- `GET /api/users/{subject}`
- `GET /api/oidc/clients/{web-client-id}`

Return only minimal profile fields (`id`, `displayName`, `username`, `email`,
`disabled`, `userGroups` IDs) and client admission fields (`isGroupRestricted`,
`allowedUserGroups` IDs). Without a directory, search uses previously verified
web sign-ins plus exact-subject entry.

## Roles and operational notes

| Web label | Stored role | Capabilities |
|---|---|---|
| Viewer | `read` | Read pages, sources, and history |
| Contributor | `contribute` | Also submit sources (auto-saved on acceptance) |
| Editor | `write` | Also edit via Git/desktop/drive and roll back |
| Manager | `admin` | Also manage wiki access, settings, archive, and optional alias |

- **Pending backend updates:** Failed Forgejo/drive projections stay visibly
  pending and block API access; use **Retry update** after recovery. Status
  refreshes never auto-retry mutations.
- **Lost one-time secrets:** If an agent-key or drive-device response is lost,
  open **Review agents** / **Review devices**, revoke the unreceived
  registration, and create a replacement.
- **Immediate offboarding:** Provider disablement is immediate only with
  back-channel logout; use **Administration** (instance owner) to suspend
  locally and revoke managed credentials immediately.
- **Deliberate deferrals:** Invitations, group grants, expiring access, access
  requests, browser ownership transfer, and browser content editing are
  intentionally omitted.
