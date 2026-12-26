# Access and recovery

Every signed-in, active user can create private wikis. The instance operator
can create one for someone else. This gives the named person ownership and
grants the operator no access through Wiki Hub. Operators still control the
underlying storage. See the [security policy](../SECURITY.md).

## Sharing and renaming

To manage access in a browser, open your configured Wiki Hub URL, sign in and
choose **My wikis → Share**. Search for a person, choose Viewer, Contributor,
Editor or Manager, and add them. Change or remove access from the same page.
Pending backend updates stay visible with an explicit retry action. See
[web setup](web-ui.md) to enable browser sign-in and the Pocket ID directory.

Recipients obtain their exact sign-in subject with `wiki whoami`. A `read` grant
allows retrieval and `wiki clone --read-only`. `contribute` also allows sources to
be ingested automatically. `write` also allows writable Git copies and rollback.
The wiki owner and its explicitly delegated admins manage shares and the wiki's
copy policy. A wiki admin gets no access to other wikis or global user settings.

To grant access, inspect it or remove it, run the relevant command below.
Replace `SUBJECT` with the recipient's sign-in subject.

```sh
wiki share starter SUBJECT --role read
wiki access starter
wiki unshare starter SUBJECT
```

The owner or a Manager can change a wiki's title with
`wiki rename starter "New title" --expected-title "Starter wiki"`. By default,
a matching `wiki/index.md` heading changes in an attributed content commit.
`--no-update-index` changes only the catalog title. A stale expected title
refuses the change. Wiki short names, repository paths and Drive folder names
stay stable. Shared wikis display the owner's name alongside their title, and
colliding labels receive further disambiguation from the server.
Only the configured owner changes a person's copy setting. Every API/MCP operation checks the current
grant. Human managed copies follow the current repository permission in Forgejo,
while agent copies are always read-only.
Removing a share stops subsequent API, Git and LFS access. Existing downloaded
content and transfers already in progress cannot be recalled.

If Forgejo is unavailable during a permission change, API access for that share is
denied and `wiki access` shows `pending: 1`. Git may retain its previous permission
until Forgejo recovers. Repeat the same share/unshare command to finish. Do not
treat a failed permission command as successful revocation. This state survives
restarts. Group synchronization, invitations and expiring shares are deferred.

## Local copies

Git copies require both the person's and the wiki's local-copy settings to allow
them. Both default to allow for existing installations. `wiki settings WIKI`
and `wiki user set SUBJECT` without a flag show the current setting and whether
its backend update is pending. Disabling copies revokes previously issued managed
Git tokens for that repository, including its owner's tokens, and removes direct
repository membership where applicable. API/MCP reading and source downloads
remain available to authorized readers. A failed change stays pending and denies
new copy credentials. Repeat it to finish after Forgejo recovers. Re-enabling
copies permits a fresh clone. Old revoked tokens do not become valid again.
These settings control supported Git copies. Readers can save content they receive
and completed downloads or previously issued download links cannot be recalled.

Use `wiki settings starter --local-copies deny` for one wiki or
`wiki user set SUBJECT --local-copies deny` for one person. To allow copies
again, change `deny` to `allow` and check for pending changes.

## Suspension and return

The configured owner can suspend a human subject with `wiki user suspend SUBJECT`.
This blocks Wiki API/MCP operations, including existing sessions and agents owned
by that person, and revokes their managed Git credentials across all wikis.
Ownership, grants, sources and history are retained. A publication already accepted
before suspension may finish. Suspension waits for it before reporting success.
An unfinished model job cannot publish after suspension succeeds.

`wiki user status SUBJECT` reports `suspended` and `pending`. A failed backend
change remains pending and blocks Wiki operations across restarts. Git may retain
its previous access until revocation completes. Repeat the same command to finish.
Only `wiki user resume SUBJECT` restores access under the current grants and copy
settings. It does not revive revoked Git tokens or explicitly revoked agent keys.
Suspend the configured owner only after changing the deployment's owner setting.
The command refuses to suspend itself. Enrollment and provider disablement remain
the identity provider's responsibility. Coordinate both actions when offboarding
a person. Changing the provider alone does not immediately block Wiki access.

## Archive and reopen

Wiki admins can run `wiki archive handbook` to seal a wiki's content from everyone,
including its owner and agents. Pages, sources, history, jobs, search, Git copies
and drive views become unavailable. Sources, history, grants and copy policies
remain stored. People can use `wiki list --include-archived` to see metadata.
Agents never see archived wikis in the catalog. Managers retain metadata, access,
settings and activity controls. `wiki reopen handbook` restores content access
under current permissions. Agents cannot archive or reopen wikis.
Admins can prepare read/contribute agent grants while archived, capped by the
active owner's role. These grants do not expose content until reopening completes.

Archiving interrupts queued and running ingests. Reopening never retries them.
A publication already in progress finishes before archive reports success.
Incomplete backend updates remain pending and sealed across restarts. Repeat
the operation to finish. Check `GET /api/wikis/handbook/archive` for status. Git
may retain its previous access until the backend update completes.

Reads already being returned may finish. Existing Git clones and downloaded files
on devices cannot be recalled. Operators' storage and backups are outside this
seal. Drive withdrawal preserves unpublished edits in application state.
On server startup, existing archives are reconciled before requests are admitted.
Old managed Git credentials are revoked and drive views withdrawn. If this cannot
finish, startup fails to prevent access to an incomplete archive.

Both transitions revoke managed Git credentials. Sync renews a writable copy's
credential when its effective write permission changes. For a revoked credential
whose permission has stayed the same, run `wiki sync DIRECTORY --refresh-credential`.
Explicit read-only copies remain read-only. Local edits are retained.

## Trash and restoration

Wiki owners can run `wiki delete handbook` to move a wiki directly to sealed,
30-day Trash. Use `wiki list --trash` to see exact purge deadlines and
`wiki restore handbook` to restore the previous state in one action. In the web
interface, Settings has **Delete wiki…** in its danger zone, and **Trash** has
Restore and permanent deletion. For permanent deletion, confirm the exact slug with
`wiki purge handbook --confirm handbook`. Purge removes content and storage while
permanently reserving the original slug and historical aliases. A new wiki needs
a different name. See [Trash procedures](clients.md#maintenance-ownership-and-trash).

## Registered agents

The configured owner can register a separate agent credential. Run the
first command, then use the returned ID to grant access.

```sh
wiki agent add source-filer --directory ./source-filer-config
wiki share starter agent:RETURNED_ID --role contribute
wiki agent list
```

Use `wiki agent revoke agent:RETURNED_ID` to retire the key.

Registration saves the credential into the agent's new private CLI configuration
and prints only metadata. Point that agent's CLI or `wiki mcp` process at the
returned directory with `WIKI_CONFIG_DIR`. It contains no human OAuth credential.
Use a separate process/account or a limited filesystem mount when handing it to
another runtime. The server stores only a hash of the revocable key. Keys remain
valid until revoked. Register a replacement to rotate one.

Agents start with no wikis and need explicit `read` or `contribute` grants. They
cannot receive write/admin access, create wikis, manage shares, obtain writable Git
credentials or roll back content. Their effective access also requires their
owner's current wiki grant. Revocation is checked by the API and on every MCP
operation, including sessions already connected. An unfinished ingest cannot
publish after its agent is revoked. A publication already underway is allowed
to finish before revocation returns.

Registered agents can obtain read-only managed Git copies of explicitly shared
wikis. Both the owner's and wiki's local-copy settings must permit this. The
agent configuration uses its own credential and backend Git account. It never
borrows the owner's OAuth or Git token. `wiki clone` and `wiki sync` with an agent
configuration always read without committing or publishing local edits, including
when its wiki grant permits ingestion. Owner access/policy changes, agent unsharing
and revocation revoke existing agent Git tokens before reporting success. A fresh
clone or `wiki sync --refresh-credential` can obtain a replacement when current
access permits it. A rejected sync preserves local files. Cached content cannot
be recalled. Agents do not receive network-drive access.

An existing Pocket ID workload can instead use
`wiki agent add source-filer --workload-client source-filer`. It starts with no
wikis and uses the same explicit grants and owner ceiling, without another local
secret. See [workload enrollment](clients.md#users-scoped-agents-and-pocket-id-workloads) for native
OAuth setup, identity binding, diagnostics and revocation.
