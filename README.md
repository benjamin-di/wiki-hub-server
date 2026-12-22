# wiki-hub

A small knowledge service built on Forgejo 17, Git LFS and Markdown. One application
provides a web interface, authenticated API, MCP tools, ingestion jobs and the `wiki` CLI.
Original documents and accepted pages live in private Git repositories. Search is
rebuildable. Ordinary ingests save automatically with source references and history.

Every active signed-in person can create private wikis they own. The configured
instance operator can also create a wiki for another person. Each wiki has its
own human owner and explicit shares; creating one for
someone else grants the operator no content access. Authentication uses an
external OAuth provider with immutable subject identifiers. New identities see
no wikis.
Migration of existing knowledge is a separate step.

New wikis start with a clean index and citation instructions. Open the overview
to upload the first source or paste text; the same recoverable ingestion pipeline
preserves originals and shows the job's outcome. Optional examples stay in Help.

## Start here

- [Self-hosting](docs/self-hosting.md): a standalone Compose example with Forgejo
  17, Pocket ID and a restricted model worker.
- [Clients](docs/clients.md): CLI, local MCP, hosted Claude/ChatGPT and agents.
- [Desktop sync](docs/dav-spike.md): OpenCloud Desktop over HTTPS (Spaces + WebDAV).
- [Web interface](docs/web-ui.md): browser sign-in, named sharing, roles and access activity;
  launch from Pocket ID's My Apps dashboard.
- [Network drive](docs/drive.md): legacy LAN-only SMB drive per person.
- [Model worker](docs/ingest-runner.md): bring a compatible model endpoint or use
  an existing trusted sandbox.
- [Operations](docs/operations.md): consistent backup, populated restore and upgrades.
- [Search](docs/search.md): how results are ranked, optional search by meaning, and how to test quality.
- [Document reader](docs/reader.md): optional internal service that reads photographed
  receipts and statements verbatim with a model.
- [Security](SECURITY.md) and [contributing](CONTRIBUTING.md).

The bundled worker returns source-backed file edits without executing model
tools or commands. It makes one configured model request per ingest; provider
failures remain visible rather than triggering an automatic paid retry.

```mermaid
flowchart LR
    Clients[CLI and MCP clients] --> Hub[Wiki Hub API and control plane]
    Identity[Identity provider] --> Hub
    Hub --> Git[Forgejo 17 and Git LFS]
    Hub --> Worker[Isolated ingest worker]
    Worker --> Model[Configured model endpoint]
```

## Development

Python 3.12+, Git and Git LFS are required. Run `make check`. Integration tests use
temporary repositories and a fake sandbox; they never contact a production wiki.
Use `python -m wiki_hub.capacity` to measure an explicitly supplied
synthetic retrieval workload; it does not establish live operating capacity.

## Usage

To manage access in a browser, open your configured Wiki Hub URL, sign in and
choose **My wikis → Share**. Search for a person, choose Viewer, Contributor,
Editor or Manager, and add them. Change or remove access from the same page.
Pending backend updates stay visible with an explicit retry action. See
[web setup](docs/web-ui.md) to enable browser sign-in and the Pocket ID directory.

Install with `uv tool install .`, then:

```sh
wiki --server https://knowledge.example.org login
wiki create starter --title "Starter wiki"
wiki contribute starter ./source.pdf
wiki status JOB_ID
wiki search starter "a question"
wiki read starter wiki/index.md
wiki docs get starter raw/SOURCE.pdf --output ./source.pdf
wiki clone starter ./starter
wiki sync ./starter
wiki log starter
wiki rollback starter COMMIT
wiki whoami
wiki share starter RECIPIENT_SUBJECT --role read
wiki access starter
wiki unshare starter RECIPIENT_SUBJECT
wiki share starter TRUSTED_ADMIN_SUBJECT --role admin
wiki settings starter --local-copies deny
wiki user set RECIPIENT_SUBJECT --local-copies deny
wiki user status RECIPIENT_SUBJECT
wiki user suspend RECIPIENT_SUBJECT
wiki user resume RECIPIENT_SUBJECT
wiki drive connect
wiki drive status
wiki drive disconnect
```

For a local MCP client, configure `wiki mcp` after signing in. The remote streamable
HTTP endpoint is `/mcp`; OAuth resource metadata is published at
`/.well-known/oauth-protected-resource/mcp`. Tools return source paths and Git revisions.

Windows stores credentials in its credential manager. On headless Unix, the CLI can
use an owner-only configuration directory when no OS keyring is available. Git
credentials are narrowly scoped and never embedded in remote URLs or printed.
Large Windows sign-in records use multiple credential-manager entries to respect
its per-entry size limit. Refresh saves a new complete record before replacing the
previous one; credentials are never written to a plaintext Windows settings file.
CI checks login and refresh with synthetic tokens on native Windows.

Local copies start with Markdown and Git LFS pointers. To retrieve an original PDF
or other source, use its cited `raw/` path with `wiki docs get` and choose a new
output file. Downloads use the current sign-in, refresh it when needed, and remove
incomplete files after a failed transfer. Existing output files are never replaced.
The server verifies original hashes in a private temporary file before serving
them, keeping application memory bounded for existing large LFS documents.

Recipients obtain their exact sign-in subject with `wiki whoami`. A `read` grant
allows retrieval and `wiki clone --read-only`. `contribute` also allows sources to
be ingested automatically. `write` also allows writable Git copies and rollback.
The wiki owner and its explicitly delegated admins manage shares and the wiki's
copy policy. A wiki admin gets no access to other wikis or global user settings.
The owner or a Manager can change a wiki's title with
`wiki rename starter "New title" --expected-title "Starter wiki"`. By default,
a matching `wiki/index.md` heading changes in an attributed content commit;
`--no-update-index` changes only the catalog title. A stale expected title
refuses the change. Wiki short names, repository paths and Drive folder names
stay stable. Shared wikis display the owner's name alongside their title, and
colliding labels receive further disambiguation from the server.
Only the configured owner changes a person's copy setting. Every API/MCP operation checks the current
grant; human managed copies follow the current repository permission in Forgejo,
while agent copies are always read-only.
Removing a share stops subsequent API, Git and LFS access. Existing downloaded
content and transfers already in progress cannot be recalled.

If Forgejo is unavailable during a permission change, API access for that share is
denied and `wiki access` shows `pending: 1`. Git may retain its previous permission
until Forgejo recovers. Repeat the same share/unshare command to finish; do not
treat a failed permission command as successful revocation. This state survives
restarts. Group synchronization, invitations and expiring shares are deferred.

Git copies require both the person's and the wiki's local-copy settings to allow
them. Both default to allow for existing installations. `wiki settings WIKI`
and `wiki user set SUBJECT` without a flag show the current setting and whether
its backend update is pending. Disabling copies revokes previously issued managed
Git tokens for that repository, including its owner's tokens, and removes direct
repository membership where applicable. API/MCP reading and source downloads
remain available to authorized readers. A failed change stays pending and denies
new copy credentials; repeat it to finish after Forgejo recovers. Re-enabling
copies permits a fresh clone; old revoked tokens do not become valid again.
These settings control supported Git copies; readers can save content they receive
and completed downloads or previously issued download links cannot be recalled.

The configured owner can suspend a human subject with `wiki user suspend SUBJECT`.
This blocks Wiki API/MCP operations, including existing sessions and agents owned
by that person, and revokes their managed Git credentials across all wikis.
Ownership, grants, sources and history are retained. A publication already accepted
before suspension may finish; suspension waits for it before reporting success.
An unfinished model job cannot publish after suspension succeeds.

`wiki user status SUBJECT` reports `suspended` and `pending`. A failed backend
change remains pending and blocks Wiki operations across restarts; Git may retain
its previous access until revocation completes. Repeat the same command to finish.
Only `wiki user resume SUBJECT` restores access under the current grants and copy
settings. It does not revive revoked Git tokens or explicitly revoked agent keys.
Suspend the configured owner only after changing the deployment's owner setting;
the command refuses to suspend itself. Enrollment and provider disablement remain
the identity provider's responsibility. Coordinate both actions when offboarding
a person; changing the provider alone does not immediately block Wiki access.

`wiki sync` on a new read-only clone fetches updates without committing or pushing
local edits. Local edits stay on the computer. Git stops when an update would
overwrite them or when the local branch has diverged. Writable clones keep the
normal commit/merge/push workflow and stop for unresolved conflicts.

Wiki owners can run `wiki delete handbook` to move a wiki directly to sealed,
30-day Trash. Use `wiki list --trash` to see exact purge deadlines and
`wiki restore handbook` to restore the previous state in one action. In the web
interface, Settings has **Delete wiki…** in its danger zone, and **Trash** has
Restore and permanent deletion. Only permanent deletion requires the exact slug:
`wiki purge handbook --confirm handbook`. Purge removes content and storage while
permanently reserving the original slug and historical aliases; a new wiki needs
a different name. See [Trash procedures](docs/clients.md#maintenance-ownership-and-trash).

Wiki admins can run `wiki archive handbook` to seal a wiki's content from everyone,
including its owner and agents. Pages, sources, history, jobs, search, Git copies
and drive views become unavailable. Sources, history, grants and copy policies
remain stored. People can use `wiki list --include-archived` to see metadata;
agents never see archived wikis in the catalog. Managers retain metadata, access,
settings and activity controls. `wiki reopen handbook` restores content access
under current permissions. Agents cannot archive or reopen wikis.
Admins can prepare read/contribute agent grants while archived, capped by the
active owner's role. These grants do not expose content until reopening completes.

Archiving interrupts queued and running ingests; reopening never retries them.
A publication already in progress finishes before archive reports success.
Incomplete backend updates remain pending and sealed across restarts; repeat
the operation to finish. Check `GET /api/wikis/handbook/archive` for status. Git
may retain its previous access until the backend update completes.

Reads already being returned may finish. Existing Git clones and downloaded files
on devices cannot be recalled. Operators' storage and backups are outside this
seal. Drive withdrawal preserves unpublished edits in application state.
On server startup, existing archives are reconciled before requests are admitted:
old managed Git credentials are revoked and drive views withdrawn. If this cannot
finish, startup fails rather than advertising an archive whose copies remain live.

Both transitions revoke managed Git credentials. Sync renews a writable copy's
credential when its effective write permission changes. For a revoked credential
whose permission has stayed the same, run `wiki sync DIRECTORY --refresh-credential`.
Explicit read-only copies remain read-only. Local edits are retained.

Use `wiki sync --all --root ~/Wikis --json` to synchronize the managed copies
directly inside a folder. Each copy uses its own saved server/credential, current
copy permission and OS lock. Other repositories are skipped. A failed copy does
not prevent the others from being checked, and the command returns failure if
any copy fails. Add `--discover` to create missing eligible copies from your
signed-in server first. Readers and contributors get read-only copies. Discovery
preserves existing folders, skips wikis whose copy policy disallows it and never
grants access. Without this flag, batch sync only updates existing copies.
See [device sync](docs/clients.md#device-sync-git) for schedulers, exclusions and WSL.

The configured owner can register a separate agent credential:

```sh
wiki agent add source-filer --directory ./source-filer-config
wiki share starter agent:RETURNED_ID --role contribute
wiki agent list
wiki agent revoke agent:RETURNED_ID
```

Registration saves the credential into the agent's new private CLI configuration
and prints only metadata. Point that agent's CLI or `wiki mcp` process at the
returned directory with `WIKI_CONFIG_DIR`; it contains no human OAuth credential.
Use a separate process/account or a limited filesystem mount when handing it to
another runtime. The server stores only a hash of the revocable key. Keys remain
valid until revoked; register a replacement to rotate one.

Agents start with no wikis and need explicit `read` or `contribute` grants. They
cannot receive write/admin access, create wikis, manage shares, obtain writable Git
credentials or roll back content. Their effective access also requires their
owner's current wiki grant. Revocation is checked by the API and on every MCP
operation, including sessions already connected. An unfinished ingest cannot
publish after its agent is revoked. A publication already underway is allowed
to finish before revocation returns.

Registered agents can obtain read-only managed Git copies of explicitly shared
wikis. Both the owner's and wiki's local-copy settings must permit this. The
agent configuration uses its own credential and backend Git account; it never
borrows the owner's OAuth or Git token. `wiki clone` and `wiki sync` with an agent
configuration always read without committing or publishing local edits, including
when its wiki grant permits ingestion. Owner access/policy changes, agent unsharing
and revocation revoke existing agent Git tokens before reporting success. A fresh
clone or `wiki sync --refresh-credential` can obtain a replacement when current
access permits it. A rejected sync preserves local files; cached content cannot
be recalled. Agents do not receive network-drive access.

Writers can submit instruction-only maintenance through `wiki_maintain` or the
[maintenance API](docs/clients.md#maintenance-ownership-and-trash), without attaching
another source. An explicitly granted agent also needs its owner's current write
access. A `maintenance-v1` worker preserves originals and references while
organizing accepted pages under the same citation and publication checks.
Human Managers can also [backfill missing reference text](docs/clients.md#maintenance-ownership-and-trash)
through the same maintenance path, with per-file publication and failure reports.
Conditional `wiki_undo_ingest` undoes only the caller's eligible latest completed
job; an uncertain reply must be inspected rather than automatically replayed.

An existing Pocket ID workload can instead use
`wiki agent add source-filer --workload-client source-filer`. It starts with no
wikis and uses the same explicit grants and owner ceiling, without another local
secret. See [workload enrollment](docs/clients.md#users-scoped-agents-and-pocket-id-workloads) for native
OAuth setup, identity binding, diagnostics and revocation.

## Operations

The server requires `WIKI_PUBLIC_URL`, `OIDC_ISSUER`, `WIKI_OIDC_CLIENT_ID`,
`WIKI_OWNER_SUBJECT`, `FORGEJO_URL`, `FORGEJO_PUBLIC_URL`, `FORGEJO_USERNAME`,
`FORGEJO_PASSWORD`, `WIKI_INGEST_URL`, and `WIKI_EXTRACTION_URL`. `OIDC_JWKS_URL` may point to the provider's
internal key endpoint; token issuer and audience checks still use the public URLs.
`WIKI_STATE_DIR` and `WIKI_WORKSPACE_DIR` contain persistent state and working copies.
Run one application worker. Ingests are serialized per wiki.
Source parsing requires a separately capped [extraction service](docs/extraction-service.md).
The optional [document reader](docs/reader.md) (`wiki-reader`) takes `WIKI_READER_EXTRACTION_URL`,
`WIKI_READER_MODEL_BASE_URL`, `WIKI_READER_MODEL` (required), `WIKI_READER_MODEL_KEY_FILE`
(optional API key file), `WIKI_READER_TOKENS_FILE` (caller tokens),
`WIKI_READER_MAX_INFLIGHT` (default `2`) and `WIKI_READER_PORT` (default `8300`).

The optional [similarity service](docs/search.md#search-by-meaning) (`wiki-embedder`) takes
`WIKI_EMBEDDER_PORT` (default `8400`), `WIKI_EMBEDDER_THREADS` (default `4`) and
`WIKI_EMBEDDER_MODEL_DIR`; point the server at it with `WIKI_EMBEDDER_URL`.

`/health` reports process availability; it does not prove provider access or model
quality. After deployment, check login, Git/LFS, a real ingest, source-backed retrieval,
rollback and a populated restore separately. Interrupted jobs remain visible after a
restart. An indexing failure cannot undo an accepted Git commit.

Back up Forgejo configuration, databases, repositories and LFS together with the
identity provider and application state. Stop writes while taking a consistent copy,
then restart before uploading the copy off-site. Rehearse restores on a separate
instance. API and MCP reads recheck access after waiting for repository work and
before returning content, including original-source downloads. Content already
sent or downloaded cannot be revoked remotely.
