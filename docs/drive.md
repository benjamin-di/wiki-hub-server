# Network drive (legacy SMB)

> **Note:** OpenCloud Desktop over HTTPS ([desktop sync](dav-spike.md),
> `/desktop` in the Web UI) is the primary recommended desktop sync path. The
> SMB drive below is the legacy LAN-only option. Never expose SMB to the
> internet.

## Connect and disconnect

- **Windows:** Open `/drive/windows` in a browser (or run
  `irm https://wiki.example.com/drive/windows | iex` in PowerShell, no admin
  rights needed). Disconnect via `?action=disconnect`.
- **CLI:** `wiki drive connect`, `wiki drive status`, `wiki drive disconnect`.
- **Pending revocation:** Removing a local mapping does not confirm server
  revocation. Repeat disconnect after closing open SMB sessions until the file
  server confirms the account and its sessions are absent.

## Folder boundaries

| Folder | Read | Contribute | Write / Admin (open wiki) |
|---|---|---|---|
| `wiki/` | Read-only | Read-only | Edit Markdown pages |
| `output/` | Read-only | Read-only | Edit text and binary files |
| `raw/` | Read-only | Add drops (accepted originals read-only) | Same as contribute |
| `reference/`, generated `AGENTS.md` | Read-only | Read-only | Read-only |

Never run Git against the mapped drive. Saved pages publish after
`WIKI_DRIVE_EDIT_QUIET_SECONDS` (default 20s) via three-way merge; conflicting
edits are preserved beside the page as `name (your edit, conflict …)` and never
auto-published.

## Operator configuration

Enable SMB drive by setting all three of `WIKI_DRIVE_DIR` (single filesystem
with POSIX ACLs and user xattrs), `WIKI_DRIVE_CONTROL_DIR`, and
`WIKI_DRIVE_SERVER` (dedicated DNS name). Optional: `WIKI_DRIVE_OBSERVED_FILE`
(mount its parent directory read-only in the Hub), `WIKI_DRIVE_SHARE` (`wikis`),
`WIKI_DRIVE_DOMAIN`, `WIKI_DRIVE_INBOX_SHARE`, `WIKI_DRIVE_REFRESH_SECONDS` (60),
`WIKI_DRIVE_CONFIRM_SECONDS` (20), `WIKI_DRIVE_EDIT_QUIET_SECONDS` (20),
`WIKI_DRIVE_EDIT_SCAN_SECONDS` (5), `WIKI_DRIVE_DAILY_INGESTS` (30).

- Run Samba with [`examples/drive/smb.conf`](../examples/drive/smb.conf) and the
  pinned account agent [`examples/drive/drive-agent.sh`](../examples/drive/drive-agent.sh)
  (`drive-agent/3`, `once` before `smbd`, then `loop`).
- Reserved file-server ID ranges: devices `wd<n>` (UID `600000+n`), person
  groups `wp<n>` (GID `700000+n`), `wikidrive` (GID `699999`); hosted sessions
  `ws<n>` (UID `900000+n`), `wr<n>` (GID `800000+n`), `wikisessions` (GID `799999`).
- Restrict each share with its own `valid users` (not globally, or Explorer
  `IPC$` browsing breaks).

## Backup and storage ownership recovery

Stop the Hub, Samba, and account agent (or snapshot atomically) before backing
up. Include `views/`, `parked/`, `staging/`, `retained/`, `inbox/` (if enabled),
`drive-manifests/`, `drive-unpublished/`, `drive-storage-receipt.json`, both
`.wiki-hub-storage-id` markers, `WIKI_DRIVE_CONTROL_DIR`, and `/var/lib/samba`,
preserving ACLs and xattrs. `shared/` and `lfs/` are rebuildable.

`drive-storage-receipt.json` binds root paths, filesystem device/inode IDs, and
configuration. Disabling Drive or pointing at a new empty directory never
establishes withdrawal or migration; moving roots requires an offline,
reviewed receipt migration on isolated copies.

Wiki Hub 5.4.0 cannot read 6.0 Drive views; after a failed upgrade, fix forward
or restore the pre-upgrade recovery point.
