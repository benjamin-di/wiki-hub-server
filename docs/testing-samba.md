# Real Samba drive qualification

`tests/test_drive_samba_integration.py` is an opt-in integration suite that runs
the Drive agent and Hub against real `smbd` and encrypted SMB 3.1.1 clients in a
disposable, network-isolated container.

## Prerequisites

Provide a **locally loaded immutable image** (never pulled automatically) with:
`/bin/sh`, BusyBox-compatible `adduser`/`addgroup`/`deluser`/`delgroup`,
`smbd`, `smbclient`, `smbstatus` (with JSON lock reporting), `smbpasswd`,
`pdbedit`, `jq`, Python 3.12+ with runtime deps and `pytest`, Git, and Git LFS.

## Run

```bash
export WIKI_SAMBA_TEST_IMAGE=sha256:YOUR_LOADED_IMAGE_ID
# Optional: export WIKI_SAMBA_TEST_ENGINE=podman
WIKI_SAMBA_INTEGRATION=1 uv run --locked pytest tests/test_drive_samba_integration.py
```

`WIKI_SAMBA_TEST_IMAGE` accepts a full `sha256:` image ID or a digest-pinned
reference (`@sha256:<64 hex>`). Without `WIKI_SAMBA_INTEGRATION=1`, the suite
skips explicitly. On container-engine cleanup failure, remove any leftover
`wiki-samba-qualification-*` container manually.
