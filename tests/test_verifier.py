import hashlib
import io
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyrage
import pytest
from pydantic import SecretStr
from pyrage.x25519 import Identity

from conftest import LiveDatabase
from pgsafe.config import CheckConfig, ConfigError
from pgsafe.dumper import backup_database
from pgsafe.manifest import Manifest, Verification, read_manifest, write_manifest
from pgsafe.postgres import PostgresError, Server, query, server_from_config
from pgsafe.storage.local import LocalStorage
from pgsafe.verifier import BadBackupError, restore_backup, verify_backup

SERVER = Server("throwaway", 5432, "postgres", SecretStr("hunter2"), "postgres")
IDENTITY = Identity.generate()
HAS_ORDERS = CheckConfig(name="has-orders", sql="SELECT 1 FROM orders LIMIT 1", expect="non_empty")
COUNT = CheckConfig(name="count", sql="SELECT count(*) FROM orders", expect="equals", value=500)
IMPOSSIBLE = CheckConfig(
    name="impossible", sql="SELECT count(*) FROM orders", expect="equals", value=-1
)

class FakeServer:
    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._log = folder / "calls.log"
        self._log.touch()
        self.version("17.2")
        self.psql("echo 500")
        self.pg_restore("cat >/dev/null")

    def version(self, version: str) -> None:
        (self._folder / "version").write_text(version, encoding="utf-8")

    def psql(self, check: str, relations: str = "echo 0") -> None:
        self._script(
            "psql",
            f"""if [ -e '{self._folder}/down' ]; then echo 'connection refused' >&2; exit 2; fi
            case "$*" in
            *server_version*) cat '{self._folder}/version' ;;
            *"CREATE DATABASE"*|*"DROP DATABASE"*|*"SELECT 1") ;;
            *pg_class*) {relations} ;;
            *) {check} ;;
            esac""",
        )

    def pg_restore(self, body: str, version: str = "18.6") -> None:
        answer = f"echo 'pg_restore (PostgreSQL) {version}'"
        self._script("pg_restore", f'if [ "$1" = --version ]; then {answer}; exit; fi\n{body}')

    @property
    def calls(self) -> str:
        return self._log.read_text(encoding="utf-8")

    @property
    def restored(self) -> bool:
        return "pg_restore --dbname" in self.calls

    @property
    def cleaned_up(self) -> bool:
        return self.calls.count("CREATE DATABASE") == self.calls.count("DROP DATABASE") == 1

    def _script(self, name: str, body: str) -> None:
        path = self._folder / name
        log = f"echo \"{name} $*\" >> '{self._log}'"
        path.write_text(f"#!/bin/sh\n{log}\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

@pytest.fixture
def fake_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    folder = tmp_path / "server-bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return FakeServer(folder)

@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path / "backups")

"""Store a small backup without needing pg_dump."""
def store_backup(storage: LocalStorage, encrypted: bool = False, **changes: Any) -> Manifest:
    data = b"a dump"
    fields: dict[str, Any] = {
        "db": "shop",
        "server_version": "17.2",
        "created_at": datetime(2026, 12, 22, 8, 30, tzinfo=UTC),
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "encrypted": encrypted,
        "pgsafe_version": "0.1.0",
    }
    manifest = Manifest(**(fields | changes))
    body = pyrage.encrypt(data, [IDENTITY.to_public()]) if encrypted else data
    storage.put_stream(manifest.dump_key, io.BytesIO(body))
    write_manifest(storage, manifest)
    return manifest

"""Damage one byte in the middle of the stored dump."""
def flip_byte(storage: LocalStorage, manifest: Manifest) -> None:
    path = storage.root / manifest.dump_key
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 1
    path.write_bytes(data)

def recorded(storage: LocalStorage, manifest: Manifest) -> Verification:
    return read_manifest(storage, manifest.key).verification

@pytest.fixture
def live_server(live_database: LiveDatabase) -> Server:
    return server_from_config(live_database.config, live_database.password)

def leftovers(server: Server) -> str:
    return query(server.env(), "SELECT datname FROM pg_database WHERE datname ~ '^pgsafe_verify_'")

@pytest.mark.integration
@pytest.mark.parametrize("encrypted", [False, True])
def test_good_backup_passes(
    live_database: LiveDatabase, live_server: Server, storage: LocalStorage, encrypted: bool
) -> None:
    recipient = IDENTITY.to_public() if encrypted else None
    manifest = backup_database(live_database.config, live_database.password, storage, recipient)

    result = verify_backup(manifest, [HAS_ORDERS, COUNT], live_server, storage, IDENTITY)

    assert result.verification.status == "passed"
    assert [check.passed for check in result.verification.checks] == [True, True]
    assert read_manifest(storage, manifest.key) == result
    assert leftovers(live_server) == ""

@pytest.mark.integration
@pytest.mark.parametrize("encrypted", [False, True])
def test_flipped_byte_fails(
    live_database: LiveDatabase, live_server: Server, storage: LocalStorage, encrypted: bool
) -> None:
    recipient = IDENTITY.to_public() if encrypted else None
    manifest = backup_database(live_database.config, live_database.password, storage, recipient)
    flip_byte(storage, manifest)

    with pytest.raises(BadBackupError, match="cannot decrypt" if encrypted else "sha256"):
        verify_backup(manifest, [COUNT], live_server, storage, IDENTITY)

    assert recorded(storage, manifest).status == "failed"
    assert leftovers(live_server) == ""

@pytest.mark.integration
def test_impossible_check_fails(
    live_database: LiveDatabase, live_server: Server, storage: LocalStorage
) -> None:
    manifest = backup_database(live_database.config, live_database.password, storage)

    with pytest.raises(BadBackupError, match="check impossible: expected '-1', got '500'"):
        verify_backup(manifest, [IMPOSSIBLE, COUNT], live_server, storage)

    verification = recorded(storage, manifest)
    assert verification.status == "failed"
    # The checks after a failed one still run.
    assert [(check.name, check.passed) for check in verification.checks] == [
        ("impossible", False),
        ("count", True),
    ]
    assert leftovers(live_server) == ""

@pytest.mark.integration
def test_restore_into_an_empty_database_only(
    live_database: LiveDatabase, live_server: Server, storage: LocalStorage
) -> None:
    manifest = backup_database(live_database.config, live_database.password, storage)
    query(live_server.env(), "CREATE DATABASE restored TEMPLATE template0")
    try:
        target = Server(
            live_server.host, live_server.port, live_server.user, live_server.password, "restored"
        )
        restore_backup(manifest, target, storage)
        assert query(target.env(), "SELECT count(*) FROM orders") == "500\n"

        with pytest.raises(PostgresError, match="is not empty"):
            restore_backup(manifest, target, storage)
    finally:
        query(live_server.env(), "DROP DATABASE restored WITH (FORCE)")

@pytest.mark.parametrize(
    ("changes", "output", "passed"),
    [
        ({"expect": "non_empty"}, "echo 0", True),  # a row holding 0 is still a row
        ({"expect": "non_empty"}, "echo", True),  # a row holding NULL
        ({"expect": "non_empty"}, "true", False),
        ({"expect": "equals", "value": 500}, "echo 500", True),
        ({"expect": "equals", "value": "500"}, "echo 500", True),
        ({"expect": "equals", "value": "t"}, "echo t", True),
        ({"expect": "equals", "value": 500}, "echo 500; echo 500", False),
        ({"expect": "equals", "value": 500}, "true", False),
        ({"expect": "non_empty"}, "echo 'no such table' >&2; exit 1", False),
    ],
)
def test_check_results(
    fake_server: FakeServer,
    storage: LocalStorage,
    changes: dict[str, Any],
    output: str,
    passed: bool,
) -> None:
    manifest = store_backup(storage)
    fake_server.psql(output)
    check = CheckConfig(name="check", sql="SELECT something", **changes)

    if passed:
        verify_backup(manifest, [check], SERVER, storage)
    else:
        with pytest.raises(BadBackupError, match="check check: "):
            verify_backup(manifest, [check], SERVER, storage)

    assert recorded(storage, manifest).status == ("passed" if passed else "failed")
    assert fake_server.cleaned_up

def test_failed_restore_is_recorded(fake_server: FakeServer, storage: LocalStorage) -> None:
    manifest = store_backup(storage)
    fake_server.pg_restore("echo 'type \"geometry\" does not exist' >&2; exit 1")

    with pytest.raises(BadBackupError, match="geometry"):
        verify_backup(manifest, [COUNT], SERVER, storage)

    assert recorded(storage, manifest).status == "failed"
    assert fake_server.cleaned_up

def test_missing_dump_is_recorded(fake_server: FakeServer, storage: LocalStorage) -> None:
    manifest = store_backup(storage)
    storage.delete(manifest.dump_key)

    with pytest.raises(BadBackupError, match="missing from storage"):
        verify_backup(manifest, [], SERVER, storage)

    assert recorded(storage, manifest).status == "failed"

def test_wrong_identity(fake_server: FakeServer, storage: LocalStorage) -> None:
    manifest = store_backup(storage, encrypted=True)

    with pytest.raises(BadBackupError, match="No matching keys"):
        verify_backup(manifest, [], SERVER, storage, Identity.generate())

def test_missing_identity(fake_server: FakeServer, storage: LocalStorage) -> None:
    manifest = store_backup(storage, encrypted=True)

    with pytest.raises(ConfigError, match="identity_env"):
        verify_backup(manifest, [], SERVER, storage)

    assert recorded(storage, manifest).status == "pending"

def test_server_lost_during_a_check(fake_server: FakeServer, storage: LocalStorage) -> None:
    earlier = Verification(status="passed", duration_seconds=1.0)
    manifest = store_backup(storage, verification=earlier)
    fake_server.psql("echo 'connection to server was lost' >&2; exit 2")

    with pytest.raises(PostgresError, match="connection to server was lost"):
        verify_backup(manifest, [COUNT], SERVER, storage)

    assert recorded(storage, manifest) == earlier  # not the backup's fault
    assert fake_server.cleaned_up

def test_server_lost_during_the_restore(fake_server: FakeServer, storage: LocalStorage) -> None:
    manifest = store_backup(storage)
    fake_server.pg_restore("touch \"$(dirname \"$0\")/down\"; exit 1")

    with pytest.raises(PostgresError, match="connection refused"):
        verify_backup(manifest, [COUNT], SERVER, storage)

    assert recorded(storage, manifest).status == "pending"

@pytest.mark.parametrize(
    ("tool", "server", "source", "message"),
    [
        ("16.4", "17.2", "17.2", "pg_restore 16.4 is too old"),
        ("18.6", "17.2", "18.1", "server 17.2 is too old"),
        ("18.6", "16.4", "15.1", "needs server 17 or newer"),
    ],
)
def test_impossible_version_combinations(
    fake_server: FakeServer,
    storage: LocalStorage,
    tool: str,
    server: str,
    source: str,
    message: str,
) -> None:
    manifest = store_backup(storage, server_version=source)
    fake_server.pg_restore("exit 1", version=tool)
    fake_server.version(server)

    with pytest.raises(PostgresError, match=message):
        verify_backup(manifest, [], SERVER, storage)

    assert recorded(storage, manifest).status == "pending"
    assert "CREATE DATABASE" not in fake_server.calls

def test_older_tools_and_servers_are_fine_together(
    fake_server: FakeServer, storage: LocalStorage
) -> None:
    manifest = store_backup(storage, server_version="15.1")
    fake_server.pg_restore("cat >/dev/null", version="16.4")
    fake_server.version("16.4")

    verify_backup(manifest, [], SERVER, storage)

def test_password_is_never_an_argument(fake_server: FakeServer, storage: LocalStorage) -> None:
    verify_backup(store_backup(storage), [COUNT], SERVER, storage)

    assert fake_server.restored
    assert "hunter2" not in fake_server.calls

def test_corrupt_dump_never_reaches_the_target(
    fake_server: FakeServer, storage: LocalStorage
) -> None:
    manifest = store_backup(storage)
    flip_byte(storage, manifest)

    with pytest.raises(BadBackupError, match="sha256"):
        restore_backup(manifest, SERVER, storage)

    assert not fake_server.restored

def test_restore_is_one_transaction(fake_server: FakeServer, storage: LocalStorage) -> None:
    restore_backup(store_backup(storage), SERVER, storage)

    assert "--single-transaction" in fake_server.calls
    assert "DATABASE" not in fake_server.calls  # nothing is created or dropped