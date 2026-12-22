import hashlib
import os
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr

from conftest import LiveDatabase
from pgsafe.config import DatabaseConfig
from pgsafe.dumper import BackupError, backup_database
from pgsafe.manifest import MANIFEST_SUFFIX, list_manifests
from pgsafe.storage.base import ByteReader, StorageError
from pgsafe.storage.local import LocalStorage

PASSWORD = SecretStr("hunter2")
DATABASE = DatabaseConfig(
    name="shop", host="db", dbname="shop", user="shop", password_env="SHOP_DB_PASSWORD"
)

@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path / "backups")

class FakeTools:
    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self.server("17.2 (Debian 17.2-1.pgdg120+1)")
        self.dump("echo data")

    def server(self, version: str) -> None:
        self._script("psql", f"echo '{version}'")

    def dump(self, body: str, version: str = "18.6") -> None:
        answer = f"echo 'pg_dump (PostgreSQL) {version}'"
        self._script("pg_dump", f'if [ "$1" = --version ]; then {answer}; exit; fi\n{body}')

    def _script(self, name: str, body: str) -> None:
        path = self._folder / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeTools:
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return FakeTools(folder)

def test_manifest_describes_the_dump(tools: FakeTools, storage: LocalStorage) -> None:
    manifest = backup_database(DATABASE, PASSWORD, storage)

    assert manifest.server_version == "17.2"
    assert manifest.size_bytes == len(b"data\n")
    assert manifest.sha256 == hashlib.sha256(b"data\n").hexdigest()
    assert manifest.encrypted is False
    assert list(list_manifests(storage)) == [manifest]

def test_pg_dump_crash_midway_leaves_nothing(tools: FakeTools, storage: LocalStorage) -> None:
    tools.dump("echo half a dump; echo 'connection lost' >&2; exit 1")

    with pytest.raises(BackupError, match="pg_dump failed: connection lost"):
        backup_database(DATABASE, PASSWORD, storage)

    assert list(storage.list()) == []

def test_many_warnings_do_not_block_pg_dump(tools: FakeTools, storage: LocalStorage) -> None:
    tools.dump("head -c 1000000 /dev/zero >&2; echo data")

    assert backup_database(DATABASE, PASSWORD, storage).size_bytes == len(b"data\n")

@pytest.mark.parametrize("broken", [".dump", MANIFEST_SUFFIX])
def test_storage_failure_leaves_nothing(tools: FakeTools, tmp_path: Path, broken: str) -> None:
    class BrokenStorage(LocalStorage):

        def put_stream(self, key: str, stream: ByteReader) -> None:
            super().put_stream(key, stream)
            if key.endswith(broken):
                raise StorageError("connection lost")

    storage = BrokenStorage(tmp_path / "backups")

    with pytest.raises(StorageError, match="connection lost"):
        backup_database(DATABASE, PASSWORD, storage)

    assert list(storage.list()) == []

def test_storage_failure_stops_pg_dump(tools: FakeTools, tmp_path: Path) -> None:
    class RefusingStorage(LocalStorage):
        def put_stream(self, key: str, stream: ByteReader) -> None:
            raise StorageError("no such bucket")

    tools.dump("exec sleep 60")

    with pytest.raises(StorageError, match="no such bucket"):
        backup_database(DATABASE, PASSWORD, RefusingStorage(tmp_path / "backups"))

@pytest.mark.parametrize("client", ["17.0", "18.6", "19beta1"])
def test_same_or_newer_pg_dump_is_accepted(
    tools: FakeTools, storage: LocalStorage, client: str
) -> None:
    tools.dump("echo data", version=client)

    backup_database(DATABASE, PASSWORD, storage)

def test_older_pg_dump_is_rejected(tools: FakeTools, storage: LocalStorage) -> None:
    tools.dump("echo data", version="16.4")

    with pytest.raises(BackupError, match=r"pg_dump 16\.4 is too old for server 17\.2"):
        backup_database(DATABASE, PASSWORD, storage)

    assert list(storage.list()) == []

def test_missing_postgres_tools(storage: LocalStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/nowhere")

    with pytest.raises(BackupError, match="psql is not installed"):
        backup_database(DATABASE, PASSWORD, storage)

@pytest.mark.integration
def test_real_backup(live_database: LiveDatabase, storage: LocalStorage, tmp_path: Path) -> None:
    manifest = backup_database(live_database.config, live_database.password, storage)

    with storage.get_stream(manifest.dump_key) as stream:
        dump = stream.read()
    assert manifest.size_bytes == len(dump)
    assert manifest.sha256 == hashlib.sha256(dump).hexdigest()

    file = tmp_path / "shop.dump"
    file.write_bytes(dump)
    sql = subprocess.run(
        ["pg_restore", "--file=-", str(file)], capture_output=True, text=True, check=True
    ).stdout
    assert "CREATE TABLE public.orders" in sql
    assert sql.count("\tpaid\n") == 500

@pytest.mark.integration
def test_wrong_password_leaves_nothing(live_database: LiveDatabase, storage: LocalStorage) -> None:
    with pytest.raises(BackupError, match="password authentication failed") as caught:
        backup_database(live_database.config, PASSWORD, storage)

    assert "hunter2" not in str(caught.value)
    assert list(storage.list()) == []