# Self-hosting

Standalone Linux Docker Compose stack using Forgejo 17, Pocket ID, SQLite, and
the bundled `wiki-runner` worker. Configure public HTTPS for three hostnames;
supply your own model endpoint and API key.

## 1. Prepare configuration

From a tagged release root:

```sh
uv run python examples/initialize.py
```

Keep `.env` outside Git and back up its encryption key separately. Edit the
three public URLs, Pocket ID username/email, model URL/name, and API key (see
[model worker](ingest-runner.md)).

```sh
export WIKI_BUILD_VERSION="$(uv run python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
export WIKI_BUILD_REVISION="$(git rev-parse HEAD)"
docker compose --env-file .env -f examples/compose.yml build app
docker compose --env-file .env -f examples/compose.yml up -d id git
```

Keep public proxy routes disabled until the first admin account is prepared.

## 2. Configure Git and identity

Create the internal Forgejo system account once:

```sh
docker compose --env-file .env -f examples/compose.yml exec git sh -eu -c '
  forgejo --config /etc/gitea/app.ini --work-path /var/lib/gitea admin user create \
    --username "$FORGEJO_USERNAME" --password "$FORGEJO_PASSWORD" \
    --email wiki-system@example.invalid --admin --must-change-password=false
'
```

Prepare the first Pocket ID admin, scoped API, and OIDC clients:

```sh
docker compose --env-file .env -f examples/compose.yml run --rm identity-setup \
  --create-owner --enrolment-file /setup-output/enrollment.txt
```

Set `WIKI_OWNER_SUBJECT` in `.env` to the returned `owner_subject`. Enable your
HTTPS proxy routes ([`examples/Caddyfile`](../examples/Caddyfile)), open the
one-hour link in `.setup/enrollment.txt` to register your passkey, then delete
`.setup/enrollment.txt`. Omit `--create-owner` and `--enrolment-file` on later
runs.

## 3. Start and verify

```sh
docker compose --env-file .env -f examples/compose.yml up -d
curl --fail https://wiki.example.com/health
uv tool install .
wiki --server https://wiki.example.com login
wiki create starter --title "Starter wiki"
```

For people-picker search before first login, configure a read-only directory
adapter as described in [web interface](web-ui.md) (never use a Pocket ID admin
key). Pin `WIKI_HUB_IMAGE` by version or digest; back up `app`, `workspaces`,
`git-data`, `git-config`, and `identity` volumes together (see
[operations](operations.md)).

## Existing services and other OIDC providers

- **Existing Forgejo 17:** Set `FORGEJO_URL`, `FORGEJO_PUBLIC_URL`,
  `FORGEJO_USERNAME`, `FORGEJO_PASSWORD`. Disable user-editable Git hooks,
  registration, actions, and migrations; keep managed repos private.
- **Other OIDC providers:** Must issue RS256 RFC 9068 access JWTs (`typ: at+jwt`,
  `sub`, `iat`, `exp`, exact `/mcp` audience, `wiki:access` scope), expose JWKS,
  and support device flow + refresh tokens. Register hosted clients using
  [clients.md](clients.md).

Reference: [Forgejo 17](https://forgejo.org/docs/v17.0/admin/installation/docker/),
[Pocket ID](https://pocket-id.org/docs/setup/installation).
