# pgsafe

Backups you never tested are not backups. pgsafe takes them, restores them, and
tells you when they are broken.

**Status:** early development. `backup` and `list` work. The other commands exit with
an error until they are implemented.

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

`pg_dump` and `psql` must be installed, and `pg_dump` must be at least as new as the
server.

```bash
uv run --env-file .env pgsafe backup --config examples/pgsafe.dev.yaml
uv run --env-file .env pgsafe list --config examples/pgsafe.dev.yaml
```

Each backup is a `.dump` file (`.dump.age` if encrypted) with a `.manifest.json` next to
it. The manifest is written last, so a dump without one is unfinished and isn't listed.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | OK |
| 1 | Backup failed |
| 2 | Verification failed |
| 3 | Config error or mistyped command |