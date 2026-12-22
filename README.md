# pgsafe

Backups you never tested are not backups. pgsafe takes them, restores them, and
tells you when they are broken.

**Status:** version 0.3.0. All commands work, also as a Docker image, and `deploy/vm/` runs them
every night on a VM.

## Docker image

`ghcr.io/avik0928/pgsafe` runs on arm64 and amd64, as a non-root user (uid 10001). It
contains the Postgres 17 client tools, for source servers up to version 17:

```bash
docker run --rm --init --env-file .env \
  -v "$PWD/pgsafe.yaml:/etc/pgsafe.yaml:ro" \
  ghcr.io/avik0928/pgsafe:0.3.0 run --config /etc/pgsafe.yaml
```

- Inside a container, `localhost` is the container itself. Use names or addresses that can be
  reached from there, in the config and in `VERIFY_DATABASE_URL`.
- The user in the container must be able to read the config file.
- Add `--stop-timeout 60`, so that `docker stop` leaves enough time to clean up. The default is
  10 seconds.

Build it yourself and try it on the dev databases:

```bash
docker compose -f docker-compose.dev.yaml build pgsafe
docker compose -f docker-compose.dev.yaml run --rm pgsafe run --config /etc/pgsafe.yaml
```

For newer servers, add `--build-arg PG_MAJOR=18` to the build. A release is made by pushing a
tag such as `v0.3.0` that matches the version in `pyproject.toml`.

## Run it on a VM

`deploy/vm/` has everything for one Ubuntu VM: a Compose file with a demo database, a config
for R2, a systemd service and timer, and a script that sets it all up. Copy the folder to the
VM and run the script there:

```bash
scp -r deploy/vm ubuntu@VM_ADDRESS:pgsafe-vm
ssh ubuntu@VM_ADDRESS
sudo bash pgsafe-vm/bootstrap.sh
```

The first time, it stops and lists the values to fill in, in `/opt/pgsafe/.env` and
`/opt/pgsafe/pgsafe.yaml`. Then run it again. It never overwrites those two files, so it is
also the way to install an update.

```bash
systemctl list-timers pgsafe.timer          # when is the next run?
sudo systemctl start pgsafe.service         # run now, and wait for the result
journalctl -u pgsafe.service -n 50          # what happened?
cd /opt/pgsafe
sudo docker compose run --rm pgsafe list    # any other command
```

- The timer runs at 02:30 in India. If the VM was off, it runs as soon as it is back.
- Each run gets a new verify server, which is deleted afterwards.
- No ports are published. Only SSH has to be open.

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

Instead of passing `--config` each time, you can set `PGSAFE_CONFIG` to the path.

## Usage

`pg_dump`, `pg_restore` and `psql` must be installed, and at least as new as the server.

```bash
uv run --env-file .env pgsafe backup --config examples/pgsafe.dev.yaml
uv run --env-file .env pgsafe verify --config examples/pgsafe.dev.yaml
uv run --env-file .env pgsafe list --config examples/pgsafe.dev.yaml
```

Each backup is a `.dump` file (`.dump.age` if encrypted) with a `.manifest.json` next to
it. The manifest is written last, so a dump without one is unfinished and isn't listed.

### Run

```bash
uv run --env-file .env pgsafe run --config examples/pgsafe.dev.yaml
```

This is the command to schedule. For each database it takes a backup, verifies that backup
(if `verify.enabled` is true) and then prunes old ones. If a step fails, the remaining steps
are skipped for that database, so old backups are only deleted after a good new one. The
other databases still run. The last line of the output sums up the run.

If it is told to stop (SIGTERM, for example from `systemctl stop` or `docker stop`), it first
removes the unfinished dump and the throwaway database, and sends the failure webhook. Then
it exits with 143. A backup that was already finished stays, but isn't verified.

### Notifications

Both are optional, and only `pgsafe run` sends them:

```yaml
notify:
  webhook_url_env: WEBHOOK_URL
  heartbeat_url_env: HEARTBEAT_URL
```

- **Webhook:** a Discord message when something failed or the run was stopped. Create the URL
  in Discord under Server Settings > Integrations > Webhooks. The message includes the error
  text, which can contain host names and the result of a failed check.
- **Heartbeat:** a GET request after a run without failures, for a monitor such as
  healthchecks.io that raises the alarm when it stops hearing from you. This also covers
  what the webhook can't: a machine that is off, or a config file that can't be read.

Each is tried up to 3 times, with a timeout of 5 seconds. If it still fails, you get a
warning in the output, but the exit code stays the same.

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

### Prune

```bash
uv run --env-file .env pgsafe prune --config examples/pgsafe.dev.yaml --dry-run
```

Leave out `--dry-run` to delete. A backup is kept if at least one rule wants it:

| Setting | Keeps |
|---|---|
| `keep_last` | the newest backups |
| `keep_daily` | the newest backup of each of the last days that have one |
| `keep_weekly` | the same for weeks, starting on Monday |
| `keep_monthly` | the same for months |

- Days, weeks and months are in UTC. Those without a backup don't count, so nothing expires
  just because new backups stopped.
- The newest verified backup is always kept.
- Failed backups don't count for any rule. They are deleted once a newer backup passes.
- Dumps without a manifest are unfinished. They are deleted after one day.
- Backups of databases that are no longer in the config are never touched.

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
| 1 | Backup, restore or prune failed |
| 2 | Verification failed, or the backup to restore is corrupt |
| 3 | Config error, mistyped command, or `restore` without `--yes` |
| 143 | Stopped by SIGTERM |

If several databases fail in one `pgsafe run`, a failed backup decides the code first, then
a failed verification, then a failed prune.