# pgsafe

Backups you never tested are not backups. pgsafe takes them, restores them, and
tells you when they are broken.

**Status:** early development. `backup`, `list`, `verify` and `restore` work. `run` and
`prune` exit with an error until they are implemented.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync
cp .env.example .env
docker compose -f docker-compose.dev.yaml up -d --wait
uv run pgsafe --help
```

Run all checks:

```bash
uv run ruff check && uv run mypy src && uv run pytest
```

The compose file starts two servers: the database to back up on port 5432, and a throwaway
one for `pgsafe verify` on port 5433. The second lives in memory.

Delete the dev database, so the next `up` seeds it again:

```bash
docker compose -f docker-compose.dev.yaml down -v
```

## Configuration

One YAML file describes what to back up and where. Start from an example:

- `examples/pgsafe.dev.yaml` stores backups in a local folder, for development
- `examples/pgsafe.r2.yaml` stores backups in Cloudflare R2

Settings ending in `_env` hold the **name** of an environment variable, never the
secret itself. Unknown settings are errors, so a typo can't be silently ignored.

## Usage

`pg_dump`, `pg_restore` and `psql` must be installed, and at least as new as the server.

```bash
uv run --env-file .env pgsafe backup --config examples/pgsafe.dev.yaml
uv run --env-file .env pgsafe verify --config examples/pgsafe.dev.yaml
uv run --env-file .env pgsafe list --config examples/pgsafe.dev.yaml
```

Each backup is a `.dump` file (`.dump.age` if encrypted) with a `.manifest.json` next to
it. The manifest is written last, so a dump without one is unfinished and isn't listed.

### Verify

`pgsafe verify` takes the newest backup of every database, or the one given with `--key`:

1. download and decrypt it into a temporary file, and check its sha256
2. restore it into a new database on the server that `verify.url_env` points to
3. run the configured checks
4. drop that database, and write the result into the manifest

`non_empty` passes if the query returns at least one row, so don't use it with `count(*)`,
which always returns one. `equals` compares the result as text; Postgres prints true as `t`.

A backup that doesn't decrypt, restore or pass its checks is marked `failed`. If the server
is down or R2 can't be reached, we learn nothing about the backup: the command also exits
with 2, but the manifest keeps its earlier result.

The throwaway server:

- must be at least as new as the source server, and 17 or newer if `pg_restore` is
- needs the same extensions as the source database, or good backups are marked `failed`
- needs any roles named in row-level security policies, for the same reason, but no others

The temporary file is not encrypted, and needs as much space as the dump. Set `TMPDIR` to
put it on another disk.

### Restore

Create an empty database, put its URL in an environment variable, and pass that variable's
name:

```bash
psql postgresql://shop:shop_dev@localhost:5432/shop -c "CREATE DATABASE shop_restored"
uv run --env-file .env pgsafe restore --config examples/pgsafe.dev.yaml \
  --target-env RESTORE_DATABASE_URL
```

This only shows what would happen. Add `--yes` to do it. It restores the newest backup;
use `--key` for another one, or `--db` if you have several databases.

The restore happens in one transaction, so it either completes or changes nothing. A target
that already has tables is refused. Everything will belong to the user in the URL, and
grants are not restored.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | OK |
| 1 | Backup or restore failed |
| 2 | Verification failed, or the backup to restore is corrupt |
| 3 | Config error, mistyped command, or `restore` without `--yes` |