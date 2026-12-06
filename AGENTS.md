# Wiki Hub development

Code, tests, examples, and docs are published. Keep deployment config, people,
private domains, credentials, and real wiki content out of this repo. Use
synthetic fixtures and reserved example domains; never save a live response as a
test fixture.

Run `make check`. Tests use disposable Git/LFS repos and fake endpoints—never
real accounts or model APIs. `make check-lint` validates `wiki` CLI declarations
against `surface.json` and [CLI reference](docs/cli-reference.md); after an
intentional CLI change, run `uv run python scripts/surface.py update`. Keep the
Python 3.12 server and Windows credential path working.

## Invariants

- **Filing:** Put new files in `raw/` and run `wiki sync` (human contribute
  access), or `wiki contribute WIKI FILE --to raw/FOLDER` (scoped agent). Check
  acceptance with `wiki status JOB --wait`. Never commit originals or edit
  accepted `raw/` or `reference/` files.
- **Access:** The control plane decides access; Forgejo stores accepted Git/LFS
  content. Recheck current grants on every API/MCP call, including connected
  sessions. Agent grants are capped by their owner's access. Copy-policy changes
  must revoke existing managed Git credentials before reporting success; never
  treat pending backend changes as complete.
- **Ingestion:** Preserve originals and faithful references. Model workers
  cannot edit root instructions, run privileged Git commands, or read other
  wikis. Ordinary ingests commit automatically; failed/uncertain jobs stay
  visible with no automatic model retry. Never force-merge or publish unresolved
  conflicts. Rehearse schema changes on copied state.
- **Public export:** Public workflows must run using only public dependencies
  and `GITHUB_TOKEN`; never add private deployment paths or dependencies.
