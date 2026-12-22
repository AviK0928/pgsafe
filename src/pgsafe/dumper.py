import hashlib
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
from pgsafe.postgres import (
    PostgresError,
    client_version,
    major,
    server_from_config,
    server_version,
)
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
    env = server_from_config(database, password).env()
    try:
        source_version = server_version(env)
        _check_versions(client_version("pg_dump", env), source_version)
    except PostgresError as error:
        raise BackupError(str(error)) from error

    created_at = datetime.now(UTC)
    encrypted = recipient is not None
    dump_key = make_dump_key(database.name, created_at, encrypted)
    try:
        size_bytes, sha256 = _stream_dump(env, storage, dump_key, recipient)
        manifest = Manifest(
            db=database.name,
            server_version=source_version,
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

def _check_versions(client: str, server: str) -> None:
    if major(client) < major(server):
        raise BackupError(
            f"pg_dump {client} is too old for server {server}; "
            f"install version {major(server)} or newer"
        )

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