""" CLI for pgsafe """
from enum import IntEnum
from pathlib import Path
from typing import Annotated, NoReturn

import typer
import typer.models

app = typer.Typer(
    name = "pgsafe",
    help = "Backup PostgreSQL databases and prove restores.",
    no_args_is_help = True,
)

"""Process exit codes"""
class ExitCode(IntEnum):
    OK = 0
    BACKUP_FAILED = 1
    VERIFICATION_FAILED = 2
    CONFIG_ERROR = 3

"""Exit with CONFIG_ERROR if the config file doesnt exist"""
def _require_config(path: Path) -> Path:
    if not path.is_file():
        typer.echo(f"Config file not found: {path}", err=True)
        raise typer.Exit(ExitCode.CONFIG_ERROR)
    return path

ConfigOption = Annotated[
    Path,
    typer.Option(
        "--config",
        "-c",
        help = "Path to the YAML config file",
        callback=_require_config,
    ),
]

"""Fail with large flashlights: STUB IS NOT SUCCESSFUL BACKUP"""
def _not_implemented(command: str) -> NoReturn:
    typer.echo(f"pgsafe {command} not implemented: {command}", err=True)
    raise typer.Exit(ExitCode.BACKUP_FAILED)

"""Dump, Checksum and Upload every configured database"""
@app.command()
def backup(config: ConfigOption) -> None:
    _not_implemented("backup")

"""Restore the latest backups in a throwaway Postgres and verify them"""
@app.command()
def verify(config: ConfigOption) -> None:
    _not_implemented("verify")

"""Do all: Backup, Verify, Prune and Notify"""
@app.command()
def run(config: ConfigOption) -> None:
    _not_implemented("run")

"""List the backups in storage"""
@app.command(name = "list")
def list_backups(config: ConfigOption) -> NoReturn:
    _not_implemented("list_backups")

"""Restore backup into a real DB"""
@app.command()
def restore(
        config: ConfigOption,
        yes: Annotated[bool, typer.Option("--yes", help = "Confirm writing to the target")]=False,
) -> None:
    _not_implemented("restore")

"""Delete backups outside the retention policy"""
@app.command()
def prune(config: ConfigOption) -> None:
    _not_implemented("prune")

