import hashlib
import os
import re
import subprocess
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from importlib.metadata import version
from tempfile import TemporaryFile
from typing import IO, cast

from pydantic import SecretStr
from pyrage.x25519 import Recipient

from pgsafe.config import DatabaseConfig
from pgsafe.encryption import encrypting
from pgsafe.manifest import MANIFEST_SUFFIX, Manifest, make_dump_key, write_manifest
from pgsafe.storage.base import Storage

"""A backup could not be taken. The message is safe to print."""
class BackupError(Exception):
    pass

"""Dump one database into storage and return its manifest.
    If anything fails, neither the dump nor the manifest is left behind.
    """
def backup_database(
    database: DatabaseConfig,
    password: SecretStr,
    storage: Storage,
    recipient: Recipient | None = None,
) -> Manifest:
    env = _connection_env(database, password)
    server_version = _server_version(env)
    _check_versions(_client_version(env), server_version)

    created_at = datetime.now(UTC)
    encrypted = recipient is not None
    dump_key = make_dump_key(database.name, created_at, encrypted)
    try:
        size_bytes, sha256 = _stream_dump(env, storage, dump_key, recipient)
        manifest = Manifest(
            db=database.name,
            server_version=server_version,
            created_at=created_at,
            size_bytes=size_bytes,
            sha256=sha256,
            encrypted=encrypted,
            pgsafe_version=version("pgsafe"),
        )
        write_manifest(storage, manifest)
    except BaseException:  # also clean up on Ctrl+C
        _discard(storage, dump_key)
        raise
    return manifest

"""Connection settings for the Postgres tools, which read them from the environment.
    Command-line arguments are visible to every user of the machine; these are not.
    """
def _connection_env(database: DatabaseConfig, password: SecretStr) -> dict[str, str]:
    return {
        "PGCONNECT_TIMEOUT": "10",
        **os.environ,
        "PGHOST": database.host,
        "PGPORT": str(database.port),
        "PGDATABASE": database.dbname,
        "PGUSER": database.user,
        "PGPASSWORD": password.get_secret_value(),
    }

"""Ask the server for its version, such as `17.2`."""
def _server_version(env: dict[str, str]) -> str:
    query = ["psql", "--no-psqlrc", "--no-password", "--tuples-only", "--no-align"]
    output = _run([*query, "--command", "SHOW server_version"], env)
    # Debian's packages say "17.2 (Debian 17.2-1.pgdg120+1)".
    return output.split()[0]

def _client_version(env: dict[str, str]) -> str:
    return _run(["pg_dump", "--version"], env).split()[2]

def _check_versions(client: str, server: str) -> None:
    if _major(client) < _major(server):
        raise BackupError(
            f"pg_dump {client} is too old for server {server}; "
            f"install version {_major(server)} or newer"
        )

def _major(version_text: str) -> int:
    match = re.match(r"\d+", version_text)
    if match is None:
        raise BackupError(f"cannot understand Postgres version {version_text!r}")
    return int(match.group())

"""Run a short command and return its output."""
def _run(command: list[str], env: dict[str, str]) -> str:
    try:
        result = subprocess.run(  # noqa: S603 - fixed commands, and no shell
            command, env=env, capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        raise BackupError(f"{command[0]} is not installed or not on PATH") from None
    if result.returncode != 0:
        raise BackupError(f"{command[0]} failed: {result.stderr.strip()}")
    return result.stdout

"""Stream pg_dump into storage and return the dump's size and sha256."""
def _stream_dump(
    env: dict[str, str], storage: Storage, key: str, recipient: Recipient | None
) -> tuple[int, str]:
    command = ["pg_dump", "--format=custom", "--no-password"]
    with (
        TemporaryFile() as errors,
        subprocess.Popen(  # noqa: S603 - fixed command, and no shell
            command, env=env, stdout=subprocess.PIPE, stderr=errors
        ) as process,
    ):
        reader = _DumpReader(process, errors)
        with encrypting(reader, recipient) if recipient else nullcontext(reader) as body:
            try:
                storage.put_stream(key, body)
            except BaseException:
                process.kill()
                raise
        return reader.size_bytes, reader.sha256

class _DumpReader:
    def __init__(self, process: subprocess.Popen[bytes], errors: IO[bytes]) -> None:
        self._process = process
        self._output = cast("IO[bytes]", process.stdout)
        self._errors = errors
        self._hash = hashlib.sha256()
        self.size_bytes = 0

    @property
    def sha256(self) -> str:
        return self._hash.hexdigest()

    def read(self, size: int = -1, /) -> bytes:
        chunk = self._output.read(size)
        if chunk:
            self._hash.update(chunk)
            self.size_bytes += len(chunk)
        elif size != 0 and self._process.wait() != 0:
            self._errors.seek(0)
            message = self._errors.read().decode(errors="replace").strip()
            raise BackupError(f"pg_dump failed: {message}")
        return chunk

def _discard(storage: Storage, dump_key: str) -> None:
    for key in (dump_key + MANIFEST_SUFFIX, dump_key):
        with suppress(Exception):  # keep the original error, not this one
            storage.delete(key)