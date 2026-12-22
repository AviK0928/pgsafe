import hashlib
import io
import os
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr
from pyrage.x25519 import Identity

from conftest import LiveDatabase
from pgsafe.config import ConfigError
from pgsafe.dumper import BackupError, backup_database
from pgsafe.encryption import (
    EncryptionError,
    decrypting,
    encrypting,
    parse_identity,
    parse_recipient,
)
from pgsafe.storage.base import ByteReader, StorageError
from pgsafe.storage.local import LocalStorage
from test_dumper import DATABASE, PASSWORD, FakeTools

IDENTITY = Identity.generate()
RECIPIENT = IDENTITY.to_public()

@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path / "backups")

@pytest.fixture
def fake_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeTools:
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return FakeTools(folder)

def read_all(reader: ByteReader) -> bytes:
    chunks = []
    while chunk := reader.read(65536):
        chunks.append(chunk)
    return b"".join(chunks)

def encrypt(data: bytes) -> bytes:
    with encrypting(io.BytesIO(data), RECIPIENT) as reader:
        return read_all(reader)

def decrypt(data: bytes, identity: Identity = IDENTITY) -> bytes:
    with decrypting(io.BytesIO(data), identity) as reader:
        return read_all(reader)

@pytest.mark.parametrize("data", [b"", b"hello", bytes(range(256)) * 20_000])
def test_round_trip(data: bytes) -> None:
    encrypted = encrypt(data)

    assert encrypted.startswith(b"age-encryption.org/v1")
    assert b"hello" not in encrypted
    assert decrypt(encrypted) == data

def test_wrong_identity() -> None:
    with pytest.raises(EncryptionError, match="No matching keys"):
        decrypt(encrypt(b"hello"), Identity.generate())

@pytest.mark.parametrize("length", [100, 100_000, 199_000])
def test_cut_off_file_is_detected(length: int) -> None:
    with pytest.raises(EncryptionError):
        decrypt(encrypt(bytes(200_000))[:length])

def test_changed_byte_is_detected() -> None:
    data = bytearray(encrypt(bytes(200_000)))
    data[150_000] ^= 1

    with pytest.raises(EncryptionError):
        decrypt(bytes(data))

def test_stopping_early_does_not_hang() -> None:
    with encrypting(io.BytesIO(bytes(10_000_000)), RECIPIENT) as reader:
        reader.read(10)

def test_parse_keys() -> None:
    assert str(parse_recipient(SecretStr(f"{RECIPIENT}\n"))) == str(RECIPIENT)
    assert str(parse_identity(SecretStr(f"{IDENTITY}\n"))) == str(IDENTITY)

def test_swapped_keys_are_rejected_without_showing_them() -> None:
    with pytest.raises(ConfigError, match="should start with 'age1'") as caught:
        parse_recipient(SecretStr(str(IDENTITY)))
    assert str(IDENTITY) not in str(caught.value)

    with pytest.raises(ConfigError, match="should start with 'AGE-SECRET-KEY-1'"):
        parse_identity(SecretStr(str(RECIPIENT)))

def test_encrypted_backup(fake_tools: FakeTools, storage: LocalStorage) -> None:
    manifest = backup_database(DATABASE, PASSWORD, storage, RECIPIENT)

    assert manifest.encrypted is True
    assert manifest.dump_key.endswith(".dump.age")
    assert manifest.sha256 == hashlib.sha256(b"data\n").hexdigest()
    with storage.get_stream(manifest.dump_key) as stream:
        assert decrypt(stream.read()) == b"data\n"

def test_pg_dump_crash_is_reported_through_encryption(
    fake_tools: FakeTools, storage: LocalStorage
) -> None:
    fake_tools.dump("echo half a dump; echo 'connection lost' >&2; exit 1")

    with pytest.raises(BackupError, match="pg_dump failed: connection lost"):
        backup_database(DATABASE, PASSWORD, storage, RECIPIENT)

    assert list(storage.list()) == []

def test_storage_failure_stops_encrypted_pg_dump(fake_tools: FakeTools, tmp_path: Path) -> None:
    class RefusingStorage(LocalStorage):
        def put_stream(self, key: str, stream: ByteReader) -> None:
            raise StorageError("no such bucket")

    fake_tools.dump("exec sleep 60")

    with pytest.raises(StorageError, match="no such bucket"):
        backup_database(DATABASE, PASSWORD, RefusingStorage(tmp_path / "backups"), RECIPIENT)

@pytest.mark.integration
def test_real_encrypted_backup(
    live_database: LiveDatabase, storage: LocalStorage, tmp_path: Path
) -> None:
    manifest = backup_database(live_database.config, live_database.password, storage, RECIPIENT)

    with (
        storage.get_stream(manifest.dump_key) as stream,
        decrypting(stream, IDENTITY) as reader,
    ):
        dump = read_all(reader)
    assert hashlib.sha256(dump).hexdigest() == manifest.sha256

    file = tmp_path / "shop.dump"
    file.write_bytes(dump)
    sql = subprocess.run(
        ["pg_restore", "--file=-", str(file)], capture_output=True, text=True, check=True
    ).stdout
    assert sql.count("\tpaid\n") == 500