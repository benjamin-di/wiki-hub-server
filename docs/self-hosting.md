# Self-hosting

The standalone stack runs on Linux (amd64 or arm64) with Docker Compose 2.20.2 or newer,
Forgejo 17, Pocket ID and SQLite. You need a reverse proxy, three HTTPS
hostnames and a [compatible model endpoint](ingest-runner.md). Install
Python 3.11 or newer for setup. The optional CLI uses [uv](https://docs.astral.sh/uv/) and Python 3.12 or newer.
Keep public proxy routes disabled until you prepare the first admin account.

## 1. Choose a release and image

Download **Source code (zip)** or **Source code (tar.gz)** from the
[latest release](https://github.com/benjamin-di/wiki-hub-server/releases/latest).
Unpack it and run the following commands from the directory containing
`pyproject.toml`. Keep that directory for future Compose commands.

```sh
python3 examples/initialize.py
```

The initializer generates a private `.env` file and preserves existing values.
Keep it outside version control and back up its encryption key separately.
Edit the following values in `.env` before starting any containers.

- Set `WIKI_PUBLIC_URL`, `FORGEJO_PUBLIC_URL` and `OIDC_ISSUER` to the three
  public URLs. Update `WIKI_AUTHORIZED_APPS_URL` for your identity host.
- Set `WIKI_OWNER_USERNAME` and `WIKI_OWNER_EMAIL` for your first admin.
  Leave `WIKI_OWNER_SUBJECT` empty until step 2.
- Set `WIKI_MODEL_URL`, `WIKI_MODEL_NAME` and, if required, `WIKI_MODEL_API_KEY`.
  The worker must be able to reach the endpoint from inside its container.

Use the prebuilt image for the unpacked version. Run this block once after
initialization. It appends a version pin to `.env` so later Compose commands
keep using the same image. If `WIKI_HUB_IMAGE` is already present, edit that
line instead. The image tag matches the release number without its leading `v`.
You can also pin the published image digest.

```sh
version=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])') &&
printf '\nWIKI_HUB_IMAGE=ghcr.io/benjamin-di/wiki-hub-server:%s\n' "$version" >> .env
docker compose --env-file .env -f examples/compose.yml pull app
```

<details>
<summary>Optional local build from a tagged Git checkout</summary>

Use a clean Git checkout of the release tag for this path. A downloaded
archive lacks the Git revision required by the build. Initialize and configure
`.env` as above, skip the prebuilt image block and leave `WIKI_HUB_IMAGE` unset.

```sh
export WIKI_BUILD_VERSION="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
export WIKI_BUILD_REVISION="$(git rev-parse HEAD)"
docker compose --env-file .env -f examples/compose.yml build app
```

</details>

Start identity and Git. Wait for both services to become healthy.

```sh
docker compose --env-file .env -f examples/compose.yml up -d --wait id git
```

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
docker compose --env-file .env -f examples/compose.yml up -d --no-build --wait
curl --fail https://wiki.example.com/health
```

Replace the example health URL with your server URL. Open Wiki Hub, sign in
and [try the workshop walkthrough](walkthrough.md) to verify an import.
The health check alone cannot verify model access, Git or source retrieval.

For people-picker search before first login, configure a read-only directory
adapter as described in [web interface](web-ui.md) (never use a Pocket ID admin
key). Back up `app`, `workspaces`,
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
