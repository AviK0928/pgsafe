import re
import time
from enum import IntEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from pyrage.x25519 import Identity, Recipient
from typer.core import TyperGroup
from typer.exceptions import TyperException

from pgsafe.config import (
    Config,
    ConfigError,
    DatabaseConfig,
    load_config,
    resolve_secret,
)
from pgsafe.dumper import BackupError, backup_database
from pgsafe.encryption import EncryptionError, parse_identity, parse_recipient
from pgsafe.manifest import (
    MANIFEST_SUFFIX,
    Manifest,
    ManifestError,
    latest_manifest,
    list_manifests,
    read_manifest,
)
from pgsafe.postgres import PostgresError, Server, parse_server_url
from pgsafe.storage import create_storage
from pgsafe.storage.base import ObjectNotFoundError, Storage, StorageError, check_key
from pgsafe.verifier import BadBackupError, restore_backup, verify_backup

"""Process exit codes, so systemd and scripts can tell failures apart."""
class ExitCode(IntEnum):

    OK = 0
    BACKUP_FAILED = 1
    VERIFICATION_FAILED = 2
    CONFIG_ERROR = 3

class _Commands(TyperGroup):
    def make_context(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().make_context(*args, **kwargs)
        except TyperException as error:
            error.exit_code = ExitCode.CONFIG_ERROR
            raise

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().invoke(*args, **kwargs)
        except TyperException as error:
            error.exit_code = ExitCode.CONFIG_ERROR
            raise

app = typer.Typer(
    name="pgsafe",
    cls=_Commands,
    help="Back up PostgreSQL databases and prove the backups can be restored.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,  # local variables can hold passwords
)

"""Exit with CONFIG_ERROR if the config file does not exist."""
def _require_config(path: Path) -> Path:
    if not path.is_file():
        _fail(f"Config file not found: {path}", ExitCode.CONFIG_ERROR)
    return path

ConfigOption = Annotated[
    Path,
    typer.Option(
        "--config",
        "-c",
        help="Path to the YAML config file.",
        callback=_require_config,
    ),
]

KeyOption = Annotated[
    str | None,
    typer.Option("--key", help="A FILE from `pgsafe list`. Newest if left out."),
]

"""Dump, checksum and upload every configured database."""
@app.command(help="Dump, checksum and upload every configured database.")
def backup(config: ConfigOption) -> None:
    try:
        settings = load_config(config)
        storage = create_storage(settings.storage)
        recipient = _recipient(settings)
        jobs = [(db, resolve_secret(db.password_env)) for db in settings.databases]
    except ConfigError as error:
        _fail(str(error), ExitCode.CONFIG_ERROR)

    failed = 0
    for database, password in jobs:
        started = time.monotonic()
        try:
            manifest = backup_database(database, password, storage, recipient)
        except (BackupError, EncryptionError, StorageError, OSError) as error:
            # Carry on: one broken database must not stop the others.
            failed += 1
            typer.echo(f"{database.name}: FAILED: {error}", err=True)
        else:
            seconds = time.monotonic() - started
            size = _format_size(manifest.size_bytes)
            typer.echo(f"{database.name}: ok, {size} in {seconds:.1f}s, {manifest.dump_key}")

    if failed:
        _fail(f"{failed} of {len(jobs)} backups failed", ExitCode.BACKUP_FAILED)

"""List the finished backups in storage."""
@app.command(name="list", help="List the finished backups in storage.")
def list_backups(config: ConfigOption) -> None:
    try:
        manifests = list(list_manifests(create_storage(load_config(config).storage)))
    except ConfigError as error:
        _fail(str(error), ExitCode.CONFIG_ERROR)
    except (ManifestError, StorageError, OSError) as error:
        _fail(f"Cannot list backups: {error}", ExitCode.BACKUP_FAILED)

    if not manifests:
        typer.echo("No backups found.")
        return
    header = ("DATABASE", "CREATED (UTC)", "SIZE", "ENCRYPTED", "VERIFIED", "FILE")
    typer.echo(_format_table([header, *(_row(manifest) for manifest in manifests)]))

"""Restore the latest backups into a throwaway Postgres and check them."""
@app.command(help="Restore the latest backups into a throwaway Postgres and check them.")
def verify(config: ConfigOption, key: KeyOption = None) -> None:
    try:
        settings = load_config(config)
        server = _verify_server(settings)
        identity = _identity(settings)
        databases = [_database_of(settings, key)] if key else list(settings.databases)
        storage = create_storage(settings.storage)
    except ConfigError as error:
        _fail(str(error), ExitCode.CONFIG_ERROR)

    failed = 0
    for database in databases:
        try:
            manifest = _find_backup(storage, database.name, key)
            manifest = verify_backup(manifest, database.checks, server, storage, identity)
        except BadBackupError as error:
            failed += 1
            typer.echo(f"{database.name}: FAILED: {error}", err=True)
        except (ConfigError, ManifestError, PostgresError, StorageError, OSError) as error:
            # We learned nothing about the backup, but silence would look like success.
            failed += 1
            typer.echo(f"{database.name}: could not verify: {error}", err=True)
        else:
            result = manifest.verification
            typer.echo(
                f"{database.name}: verified in {result.duration_seconds:.1f}s, "
                f"checks passed: {len(result.checks)}, {manifest.dump_key}"
            )

    if failed:
        _fail(f"{failed} of {len(databases)} verifications failed", ExitCode.VERIFICATION_FAILED)

"""Do everything: backup, verify, prune and notify."""
@app.command(help="Do everything: backup, verify, prune and notify.")
def run(config: ConfigOption) -> None:
    _not_implemented("run")

"""Restore a backup into a real, empty database."""
@app.command(help="Restore a backup into a real, empty database.")
def restore(
    config: ConfigOption,
    target_env: Annotated[
        str,
        typer.Option(
            "--target-env",
            help="NAME of the environment variable that holds the target database's URL.",
        ),
    ],
    db: Annotated[
        str | None, typer.Option("--db", help="Restore the newest backup of this database.")
    ] = None,
    key: KeyOption = None,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm writing to the target.")] = False,
) -> None:
    try:
        settings = load_config(config)
        target = _target_server(target_env)
        identity = _identity(settings)
        name = _database_of(settings, key, db).name
        storage = create_storage(settings.storage)
    except ConfigError as error:
        _fail(str(error), ExitCode.CONFIG_ERROR)

    try:
        manifest = _find_backup(storage, name, key)
        typer.echo(f"Backup: {manifest.dump_key} (verification: {manifest.verification.status})")
        typer.echo(f"Target: {target}")
        if not yes:
            _fail("Nothing was changed. Add --yes to restore.", ExitCode.CONFIG_ERROR)
        restore_backup(manifest, target, storage, identity)
    except ConfigError as error:
        _fail(str(error), ExitCode.CONFIG_ERROR)
    except BadBackupError as error:
        _fail(f"Nothing was restored: {error}", ExitCode.VERIFICATION_FAILED)
    except (ManifestError, PostgresError, StorageError, OSError) as error:
        _fail(f"Nothing was restored: {error}", ExitCode.BACKUP_FAILED)
    typer.echo("Restored.")

"""Delete backups that the retention policy no longer keeps."""
@app.command(help="Delete backups that the retention policy no longer keeps.")
def prune(config: ConfigOption) -> None:
    _not_implemented("prune")

def _recipient(settings: Config) -> Recipient | None:
    if not settings.encryption.enabled or settings.encryption.recipient_env is None:
        return None
    return parse_recipient(resolve_secret(settings.encryption.recipient_env))

"""The decryption key, also when encryption is off now: older backups may need it."""
def _identity(settings: Config) -> Identity | None:
    if settings.encryption.identity_env is None:
        return None
    return parse_identity(resolve_secret(settings.encryption.identity_env))

def _verify_server(settings: Config) -> Server:
    name = settings.verify.url_env
    if name is None:
        raise ConfigError("verify.url_env is not set, so there is no server to verify on")
    return parse_server_url(name, resolve_secret(name))

def _target_server(name: str) -> Server:
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name):
        raise ConfigError("--target-env must be the NAME of an environment variable, in caps")
    return parse_server_url(name, resolve_secret(name))

def _database_of(settings: Config, key: str | None, db: str | None = None) -> DatabaseConfig:
    if key is not None and db is not None:
        raise ConfigError("use either --key or --db, not both")
    if key is not None:
        try:
            db = check_key(key).partition("/")[0]
        except ValueError as error:
            raise ConfigError(str(error)) from None
    if db is None:
        if len(settings.databases) > 1:
            raise ConfigError("several databases are configured, so add --db or --key")
        return settings.databases[0]
    for database in settings.databases:
        if database.name == db:
            return database
    raise ConfigError(f"no database named {db!r} in the config")

def _find_backup(storage: Storage, db: str, key: str | None) -> Manifest:
    if key is None:
        manifest = latest_manifest(storage, db)
        if manifest is None:
            raise ManifestError(f"no finished backup of {db}")
        return manifest
    try:
        return read_manifest(storage, key.removesuffix(MANIFEST_SUFFIX) + MANIFEST_SUFFIX)
    except ObjectNotFoundError:
        raise ManifestError(f"no finished backup called {key}") from None

def _row(manifest: Manifest) -> tuple[str, ...]:
    return (
        manifest.db,
        f"{manifest.created_at:%Y-%m-%d %H:%M:%S}",
        _format_size(manifest.size_bytes),
        "yes" if manifest.encrypted else "no",
        manifest.verification.status,
        manifest.dump_key,
    )

def _format_table(rows: list[tuple[str, ...]]) -> str:
    widths = [max(len(cell) for cell in column) for column in zip(*rows, strict=True)]
    lines = (
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    )
    return "\n".join(lines)

def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    size = float(size_bytes)
    for unit in ("KiB", "MiB", "GiB"):
        size /= 1024
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size / 1024:.1f} TiB"

"""Fail loudly: a stub must never look like a successful backup."""
def _not_implemented(command: str) -> NoReturn:
    _fail(f"pgsafe {command}: not implemented yet", ExitCode.BACKUP_FAILED)

def _fail(message: str, code: ExitCode) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(code)