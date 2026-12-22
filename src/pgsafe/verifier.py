import hashlib
import secrets
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from tempfile import TemporaryFile
from typing import IO

from pyrage.x25519 import Identity

from pgsafe.config import CheckConfig, ConfigError
from pgsafe.encryption import EncryptionError, decrypting
from pgsafe.manifest import CheckResult, Manifest, Verification, write_manifest
from pgsafe.postgres import (
    PostgresError,
    Server,
    client_version,
    major,
    query,
    run_tool,
    server_version,
)
from pgsafe.storage.base import ObjectNotFoundError, Storage

_CHUNK = 1024 * 1024

# Tables, views and sequences that a user made, ignoring those that belong to an extension.
_COUNT_RELATIONS = """
SELECT count(*)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
AND NOT EXISTS (
    SELECT FROM pg_depend d
    WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
)
"""

"""The backup itself is broken, as opposed to a server or tool we needed to test it."""
class BadBackupError(Exception):
    pass

def verify_backup(
    manifest: Manifest,
    checks: Sequence[CheckConfig],
    server: Server,
    storage: Storage,
    identity: Identity | None = None,
) -> Manifest:
    """Restore a backup into a throwaway database, run the checks and record the result.
    Raises BadBackupError, after recording it, if the backup is broken. Any other error
    means that we could not find out, so the manifest keeps its earlier result.
    """
    started = time.monotonic()
    _check_versions(manifest, server)

    results: list[CheckResult] = []
    problems: list[str] = []
    try:
        with (
            _downloaded(manifest, storage, identity) as dump,
            _throwaway_database(server) as env,
        ):
            try:
                _pg_restore(env, dump)
            except PostgresError as error:
                query(env, "SELECT 1")  # fails if the server died, which isn't the backup's fault
                raise BadBackupError(str(error)) from error
            for check in checks:
                problem = _run_check(env, check)
                results.append(CheckResult(name=check.name, passed=problem is None))
                if problem is not None:
                    problems.append(f"check {check.name}: {problem}")
    except BadBackupError as error:
        problems.append(str(error))

    verification = Verification(
        status="failed" if problems else "passed",
        checks=tuple(results),
        duration_seconds=round(time.monotonic() - started, 3),
    )
    manifest = manifest.model_copy(update={"verification": verification})
    write_manifest(storage, manifest)
    if problems:
        raise BadBackupError("; ".join(problems))
    return manifest

"""Restore a backup into an existing, empty database: completely, or not at all."""
def restore_backup(
    manifest: Manifest, target: Server, storage: Storage, identity: Identity | None = None
) -> None:
    _check_versions(manifest, target)
    if query(target.env(), _COUNT_RELATIONS).strip() != "0":
        raise PostgresError(f"{target} is not empty; restore into a new database instead")
    with _downloaded(manifest, storage, identity) as dump:
        _pg_restore(target.env(), dump, "--single-transaction")


"""Refuse combinations that would fail halfway and make a good backup look broken."""
def _check_versions(manifest: Manifest, server: Server) -> None:
    env = server.env()
    there = server_version(env)
    tool = client_version("pg_restore", env)
    source = manifest.server_version
    if major(tool) < major(source):
        raise PostgresError(f"pg_restore {tool} is too old for a backup of server {source}")
    if major(there) < major(source):
        raise PostgresError(f"server {there} is too old for a backup of server {source}")
    if major(tool) >= 17 > major(there):
        # It always sends SET transaction_timeout, which older servers reject.
        raise PostgresError(f"pg_restore {tool} needs server 17 or newer, but this is {there}")


@contextmanager
def _downloaded(
    manifest: Manifest, storage: Storage, identity: Identity | None
) -> Iterator[IO[bytes]]:
    if manifest.encrypted and identity is None:
        raise ConfigError("this backup is encrypted, so encryption.identity_env is required")

    digest = hashlib.sha256()
    with TemporaryFile() as file:
        try:
            with (
                storage.get_stream(manifest.dump_key) as source,
                decrypting(source, identity)
                if manifest.encrypted and identity
                else nullcontext(source) as body,
            ):
                while chunk := body.read(_CHUNK):
                    digest.update(chunk)
                    file.write(chunk)
        except ObjectNotFoundError:
            raise BadBackupError("the dump is missing from storage") from None
        except EncryptionError as error:
            raise BadBackupError(f"cannot decrypt the dump: {error}") from error
        if digest.hexdigest() != manifest.sha256:
            raise BadBackupError("the dump is corrupt: its sha256 does not match the manifest")
        file.seek(0)  # also flushes, so pg_restore sees everything from the start
        yield file

"""Create an empty database, yield the settings to connect to it, and always drop it."""
@contextmanager
def _throwaway_database(server: Server) -> Iterator[dict[str, str]]:
    name = f"pgsafe_verify_{secrets.token_hex(8)}"
    drop = f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"
    try:
        query(server.env(), f"CREATE DATABASE {name} TEMPLATE template0")
        yield server.env(name)
        query(server.env(), drop)
    except BaseException:  # also if we are stopped during the drop above
        with suppress(PostgresError):
            query(server.env(), drop)
        raise

"""Restore everything except what refers to roles and disks of the original server."""
def _pg_restore(env: dict[str, str], dump: IO[bytes], *options: str) -> None:
    command = [
        "pg_restore",
        "--dbname=",
        "--no-password",
        "--exit-on-error",
        "--no-owner",
        "--no-privileges",
        "--no-tablespaces",
        "--no-subscriptions",
        *options,
    ]
    run_tool(command, env, stdin=dump)

"""Return what is wrong, or None if the check passed."""
def _run_check(env: dict[str, str], check: CheckConfig) -> str | None:
    try:
        output = query(env, check.sql)
    except PostgresError as error:
        if error.connection_lost:
            raise
        return str(error)
    if check.expect == "non_empty":
        return None if output else "returned no rows"
    actual = output.strip()
    if actual == str(check.value):
        return None
    return f"expected {str(check.value)!r}, got {actual[:100]!r}"