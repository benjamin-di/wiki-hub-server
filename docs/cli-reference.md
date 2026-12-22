# Wiki CLI declarations

Generated from `wiki_hub.cli.parser` with `uv run python scripts/surface.py update`.
Inherited root options apply to subcommands. This describes parser declarations;
runtime validation and behavior need separate review.

## `wiki`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `--server` | no | `string` | `null` |
| `--version` | no | `string` | `null` |

Requires a subcommand.

## `wiki access`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki agent`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

Requires a subcommand.

## `wiki agent add`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `name` | yes | `string` | `null` |
| `--directory` | no | `string` | `null` |
| `--workload-client` | no | `string` | `null` |
| `--owner` | no | `string` | `null` |

## `wiki agent list`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

## `wiki agent revoke`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |

## `wiki archive`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki clone`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `directory` | yes | `string` | `null` |
| `--read-only` | no | `boolean` | `false` |

## `wiki contribute`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `source` | yes | `string` | `null` |
| `--instructions` | no | `string` | `""` |
| `--to` | no | `string` | `null` |
| `--submission-id` | no | `string` | `null` |

## `wiki create`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `slug` | yes | `string` | `null` |
| `--title` | no | `string` | `null` |
| `--owner` | no | `string` | `null` |

## `wiki creation-attempt`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

Requires a subcommand.

## `wiki creation-attempt inspect`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki creation-attempt list`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

## `wiki creation-attempt retire`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki delete`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki docs`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

Requires a subcommand.

## `wiki docs get`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `path` | yes | `string` | `null` |
| `--output` | yes | `string` | `null` |
| `--revision` | no | `string` | `null` |

## `wiki drive`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

Requires a subcommand.

## `wiki drive connect`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `--letter` | no | `string` | `null` |
| `--name` | no | `string` | `null` |
| `--label` | no | `string` | `"Wiki"` |

## `wiki drive devices`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `--subject` | no | `string` | `null` |

## `wiki drive disconnect`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

## `wiki drive ingest-now`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `path` | yes | `string` | `null` |

## `wiki drive revoke`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |

## `wiki drive status`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `--all` | no | `boolean` | `false` |

## `wiki jobs`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `--status` | no | `string` | `null` |
| `--limit` | no | `integer` | `50` |
| `--before` | no | `string` | `null` |

## `wiki list`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `--include-archived` | no | `boolean` | `false` |
| `--trash` | no | `boolean` | `false` |

## `wiki log`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki login`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `--no-browser` | no | `boolean` | `false` |

## `wiki mcp`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

## `wiki purge`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `--confirm` | yes | `string` | `null` |

## `wiki read`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `path` | yes | `string` | `null` |
| `--revision` | no | `string` | `null` |

## `wiki refile`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `source` | yes | `string` | `null` |
| `destination` | yes | `string` | `null` |
| `--json` | no | `boolean` | `false` |

## `wiki rename`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `title` | yes | `string` | `null` |
| `--expected-title` | yes | `string` | `null` |
| `--no-update-index` | no | `boolean` | `false` |

## `wiki reopen`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki restore`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki rollback`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `revision` | yes | `string` | `null` |

## `wiki search`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `query` | yes | `string` | `null` |
| `--limit` | no | `integer` | `10` |

## `wiki session`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

Requires a subcommand.

## `wiki session cancel`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |
| `--request-id` | yes | `string` | `null` |
| `conversation` | yes | `string` | `null` |
| `turn` | yes | `string` | `null` |

## `wiki session conversation`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |
| `--request-id` | yes | `string` | `null` |
| `--new` | no | `boolean` | `false` |

## `wiki session events`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |
| `--request-id` | yes | `string` | `null` |
| `conversation` | yes | `string` | `null` |
| `--after` | no | `integer` | `0` |

## `wiki session list`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

## `wiki session open`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki session resume`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |

## `wiki session status`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |
| `--request-id` | yes | `string` | `null` |
| `conversation` | yes | `string` | `null` |

## `wiki session stop`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |

## `wiki session submit`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `id` | yes | `string` | `null` |
| `--request-id` | yes | `string` | `null` |
| `conversation` | yes | `string` | `null` |
| `prompt` | yes | `string` | `null` |

## `wiki settings`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `--local-copies` | no | `string` | `null` |
| `--description` | no | `string` | `null` |

## `wiki share`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `subject` | yes | `string` | `null` |
| `--role` | no | `string` | `"read"` |

## `wiki short-name`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

Requires a subcommand.

## `wiki short-name get`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |

## `wiki short-name set`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `short_name` | yes | `string` | `null` |
| `--expected-short-name` | yes | `string` | `null` |
| `--expected-name-version` | yes | `integer` | `null` |

## `wiki status`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `job` | yes | `string` | `null` |
| `--wait` | no | `boolean` | `false` |
| `--timeout` | no | `integer` | `null` |
| `--json` | no | `boolean` | `false` |

Without `--wait`, a successful read exits `0` regardless of the job state.
With `--wait`, exit codes are `0` for success, `1` for failure or cancellation
(including interrupted jobs), `2` for timeout with the job still in progress,
`3` for uncertain publication, and `4` when job status could not be observed.
The command prints the final or last observed job as JSON, or `null` if it saw no job.

## `wiki sync`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `directory` | no | `string` | `null` |
| `--all` | no | `boolean` | `false` |
| `--discover` | no | `boolean` | `false` |
| `--root` | no | `string` | `null` |
| `--quiet` | no | `integer` | `null` |
| `--json` | no | `boolean` | `false` |
| `--refresh-credential` | no | `boolean` | `false` |

## `wiki transfer-owner`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `subject` | yes | `string` | `null` |
| `--operation-id` | yes | `string` | `null` |
| `--expected-owner` | yes | `string` | `null` |
| `--expected-version` | yes | `integer` | `null` |

## `wiki unshare`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `wiki` | yes | `string` | `null` |
| `subject` | yes | `string` | `null` |

## `wiki user`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |

Requires a subcommand.

## `wiki user resume`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `subject` | yes | `string` | `null` |

## `wiki user set`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `subject` | yes | `string` | `null` |
| `--local-copies` | no | `string` | `null` |

## `wiki user status`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `subject` | yes | `string` | `null` |

## `wiki user suspend`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `subject` | yes | `string` | `null` |

## `wiki whoami`

| Input | Required | Type | Default |
| --- | --- | --- | --- |
| `-h, --help` | no | `string` | `null` |
| `--access` | no | `boolean` | `false` |
