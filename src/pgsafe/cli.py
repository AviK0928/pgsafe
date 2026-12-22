import time
from enum import IntEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from pyrage.x25519 import Recipient
from typer.core import TyperGroup
from typer.exceptions import TyperException

from pgsafe.config import Config, ConfigError, load_config, resolve_secret
from pgsafe.dumper import BackupError, backup_database
from pgsafe.encryption import EncryptionError, parse_recipient
from pgsafe.manifest import Manifest, ManifestError, list_manifests
from pgsafe.storage import create_storage
from pgsafe.storage.base import StorageError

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

"""Dump, checksum and upload every configured database."""
@app.command()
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
@app.command(name="list")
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
@app.command()
def verify(config: ConfigOption) -> None:
    _not_implemented("verify")

"""Do everything: backup, verify, prune and notify."""
@app.command()
def run(config: ConfigOption) -> None:
    _not_implemented("run")

"""Restore a backup into a real database."""
@app.command()
def restore(
    config: ConfigOption,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm writing to the target.")] = False,
) -> None:
    _not_implemented("restore")

"""Delete backups that the retention policy no longer keeps."""
@app.command()
def prune(config: ConfigOption) -> None:
    _not_implemented("prune")

def _recipient(settings: Config) -> Recipient | None:
    if not settings.encryption.enabled or settings.encryption.recipient_env is None:
        return None
    return parse_recipient(resolve_secret(settings.encryption.recipient_env))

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